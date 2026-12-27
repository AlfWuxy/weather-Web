# -*- coding: utf-8 -*-
"""Public-facing business logic extracted from blueprints."""
import json
import logging
import secrets
from datetime import timedelta
from math import ceil
from urllib.parse import urlparse

from flask import (
    current_app, flash, has_request_context, jsonify, redirect, render_template, request, session, url_for,
)
from flask_login import current_user, login_user, logout_user
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from core.action_codes import DEBRIEF_OPTIONS, debrief_answers, selected_code
from core.constants import DEFAULT_CITY_LABEL, GUEST_ID_PREFIX
from core.extensions import db
from core.security import hash_identifier, hash_pair_token, hash_short_code, rate_limit_key, verify_pair_token
from core.time_utils import today_local, utcnow, ensure_utc_aware
from core.usage import log_usage_event
from core.weather import (
    get_consecutive_hot_days,
    get_weather_with_cache,
    is_heat_action_weather_ready,
    is_live_observational_weather,
    normalize_location_name,
    resolve_weather_city_label,
    weather_source_label,
)
from core.guest import GuestUser, is_guest_user
from core.db_models import (
    AlertDelivery,
    Community,
    CoolingResource,
    DailyStatus,
    Debrief,
    Pair,
    PairActionToken,
    PairLink,
    ShortCodeAttempt,
    User,
    WeatherAlert,
)
from core.notifications import create_notification
from core.heat_inputs import LOCAL, heat_notice, outdoor_notices
from services.checkin_plan import action_ids, bind_plan, plan_scope, read_plan, submitted_actions
from services.action_events import (
    InvalidTransition,
    lock_checkin_pair,
    record_checkin_items,
    record_event,
    record_page_help,
    record_seen,
    today_state,
)
from services.elder_actions import SESSION_KEY as ELDER_ACTION_SESSION_KEY, help_response, help_snapshot
from services.cooling_service import present_cooling_cards
from services.family_revision import family_weather, weather_expiry, weather_window
from services.heat_action_service import HeatActionService
from services.warning_service import family_weather_location
from services.user._common import (
    _action_plan as _shared_action_plan,
    active_cooling_resources_query,
    filter_and_sort_cooling_resources,
)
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

def _heat_risk_weather_is_ready(weather_data):
    """基础温湿热行动允许来源明确且新鲜的和风或 Open-Meteo 实况。"""
    return is_heat_action_weather_ready(weather_data)


def _store_pair_token(token):
    if token:
        session[PAIR_TOKEN_SESSION_KEY] = token


def _get_pair_token():
    return session.get(PAIR_TOKEN_SESSION_KEY)


def _clear_pair_token():
    session.pop(PAIR_TOKEN_SESSION_KEY, None)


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


def _role_landing_endpoint(role):
    """返回正式账号的默认落点。"""
    return {
        'admin': 'admin.admin_dashboard',
        'community': 'user.community_dashboard',
        'caregiver': 'user.pair_management',
        'user': 'user.pair_management',
    }.get(role, 'user.user_dashboard')


def _clear_identity_session_state():
    """清理跨身份继承会造成串写的游客资料与行动授权。"""
    for key in (
        'guest_id',
        'guest_profile',
        'guest_assessment',
        PAIR_TOKEN_SESSION_KEY,
        ELDER_ACTION_SESSION_KEY,
        'pair_session_id',
        'pair_session_code',
        _PLAN_SESSION,
    ):
        session.pop(key, None)


def _registration_form_data():
    """仅保留注册失败后可以安全回填的非敏感字段。"""
    limits = {
        'username': 80,
        'email': 120,
        'age': 10,
        'gender': 10,
        'community': 100,
    }
    return {
        field: str(request.form.get(field, '') or '')[:max_length]
        for field, max_length in limits.items()
    }


def _location_suggestions():
    """读取配置中的都昌地点建议，不触碰 Community 主数据。"""
    configured = current_app.config.get('COMMUNITY_COORDS_GCJ') or {}
    return list(configured.keys()) if isinstance(configured, dict) else []


def _render_register(form_data=None):
    return render_template(
        'register.html',
        form_data=form_data or {},
        location_suggestions=_location_suggestions(),
    )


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


def _action_plan(risk_label, *, weather_data=None, heat_result=None):
    return _shared_action_plan(
        risk_label,
        weather_data=weather_data,
        heat_result=heat_result,
    )


def _resolve_pair(short_code, token):
    short_code_hash = hash_short_code(short_code)
    pair = Pair.query.filter_by(short_code_hash=short_code_hash, status='active').first()
    if pair:
        action_token_valid = bool(token) and _validate_pair_action_token(pair, short_code, token)
        if not _pair_short_code_is_valid(pair) and not action_token_valid:
            return None, '短码已过期，请让家人重新发一个'
        if token and not action_token_valid and not _validate_pair_token_binding(pair, short_code, token):
            return None, '绑定令牌不匹配'
        return pair, None

    link = PairLink.query.filter_by(short_code_hash=short_code_hash, status='active').first()
    if not link:
        return None, '短码无效或已失效'
    # 确保从数据库读取的 datetime 是 UTC aware 的
    if link.expires_at and ensure_utc_aware(link.expires_at) <= utcnow():
        with atomic_transaction():
            link.status = 'expired'
        return None, '短码已过期，请让家人重新发一个'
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

    with atomic_transaction():
        if not pair:
            elder_code = None
            while not elder_code:
                candidate = secrets.token_urlsafe(8)
                if not Pair.query.filter_by(elder_code=candidate).first():
                    elder_code = candidate
            pair = Pair(
                caregiver_id=link.caregiver_id,
                community_code=link.community_code,
                elder_code=elder_code,
                short_code=link.short_code,
                short_code_hash=link.short_code_hash or short_code_hash,
                short_code_expires_at=_short_code_expires_at(),
                status='active',
                last_active_at=utcnow()
            )
            db.session.add(pair)
            db.session.flush()
            link.pair_id = pair.id

        link.status = 'redeemed'
        if not link.redeemed_at:
            link.redeemed_at = utcnow()
        log_security_event(
            action='short_code_redeemed',
            actor_id=getattr(current_user, 'id', None) if current_user.is_authenticated else None,
            actor_role=getattr(current_user, 'role', None) if current_user.is_authenticated else None,
            resource_type='pair_link',
            resource_id=str(link.id),
            extra_data={
                'pair_id': pair.id if pair else None,
                'short_code_hash': link.short_code_hash or short_code_hash
            }
        )
    return pair, None


def _pair_short_code_is_valid(pair):
    if not pair:
        return False
    expires_at = getattr(pair, 'short_code_expires_at', None)
    if not expires_at:
        return True
    return ensure_utc_aware(expires_at) > utcnow()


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
    if ensure_utc_aware(record.expires_at) <= utcnow():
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
    elif risk_label and not status.risk_level and status.community_code == pair.community_code:
        status.risk_level = risk_label
    return status


def _refresh_community_daily(community_code, status_date):
    from services.user._helpers import _refresh_community_daily as _refresh_community_daily_impl

    return _refresh_community_daily_impl(community_code, status_date)


def _action_channel(token=None):
    if request.path.startswith('/elder-mode'):
        return 'elder_mode'
    if token or (request.view_args or {}).get('token'):
        return 'web_token'
    return 'web_shortcode'


def _wants_json_action():
    if request.is_json:
        return True
    requested = (request.headers.get('X-Requested-With') or '').lower()
    if requested in {'xmlhttprequest', 'fetch'}:
        return True
    accept = (request.headers.get('Accept') or '').lower()
    return 'application/json' in accept and 'text/html' not in accept


def _action_payload():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        payload = {}
    return payload


def _ensure_seen_for_write(pair, channel):
    record_seen(pair, channel)


def _json_state(pair):
    return today_state(pair, today_local())


def _notify_help_requested(pair):
    """站内通知 + 可选 WxPusher；推送失败不阻断事件。"""
    from core.db_models import FamilyMember
    from services.action_events import is_test_pair

    if not pair or pair.status != 'active' or not pair.caregiver_id:
        return
    if pair.member_id is not None and not db.session.query(FamilyMember.id).filter_by(
        id=pair.member_id, user_id=pair.caregiver_id,
    ).first():
        return
    caregiver = db.session.get(User, pair.caregiver_id)
    if not caregiver:
        return
    action_url = f'/caregiver/pair/{pair.id}'
    try:
        action_url = url_for('user.caregiver_pair_detail', pair_id=pair.id)
    except Exception:
        pass
    try:
        create_notification(
            pair.caregiver_id,
            title='老人需要帮助',
            message='已记录求助，请尽快确认收到。',
            level='warning',
            category='help_requested',
            member_id=getattr(pair, 'member_id', None),
            action_url=action_url,
            meta={'type': 'help_requested', 'pair_id': pair.id},
        )
    except Exception:
        logger.warning('help_requested 站内通知失败')
        db.session.rollback()

    # 测试家庭可在本账号演练求助，不触发社区升级或外部推送。
    if is_test_pair(pair, caregiver) or any(
        (label or '').strip().lower().startswith('qa_') for label in (pair.community_code, pair.location_query)
    ):
        return

    try:
        from services.user._helpers import _notify_community_escalation
        status_date = today_local()
        today_status = DailyStatus.query.filter_by(
            pair_id=pair.id,
            status_date=status_date,
        ).first()
        if today_status and getattr(today_status, 'relay_stage', None) in {'backup', 'community', 'emergency'}:
            _notify_community_escalation([today_status], status_date)
    except Exception:
        logger.warning('community_escalation 站内通知失败')
        db.session.rollback()

    if not getattr(caregiver, 'push_enabled', False):
        return
    wx_uid = (getattr(caregiver, 'wxpusher_uid', None) or '').strip()
    if not wx_uid:
        return

    try:
        from services.push.dispatch import _generate_delivery_token
        from services.push.wxpusher import accepted, send as wxpusher_send
    except Exception:
        logger.warning('WxPusher 组件不可用')
        return

    # 求助独立于天气预警。渠道只看到固定文案，记录里不复制地址和外部错误正文。
    ok = False
    try:
        result = wxpusher_send(
            wx_uid,
            title='老人需要帮助',
            content='已记录求助，请打开照护详情确认收到。',
            url=None,
        )
        ok = accepted(result, wx_uid)
    except Exception:
        logger.info('求助推送渠道未确认受理')

    try:
        stamp = utcnow()
        alert = WeatherAlert(
            alert_date=stamp, location='家庭求助', alert_type='help_requested', alert_level='求助',
            description='老人端求助推送', source='FamilyHelp', is_official=False, starts_at=stamp,
        )
        db.session.add(alert)
        db.session.flush()
        db.session.add(AlertDelivery(
            alert_id=alert.id, user_id=caregiver.id, pair_id=pair.id, channel='wxpusher',
            status='sent' if ok else 'failed', error=None if ok else 'delivery_failed',
            delivery_token=_generate_delivery_token(), sent_at=stamp,
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.warning('求助推送记录写入失败')


def _remember_checkin(pair):
    """一次请求只服务一个绑定。仅在请求内部保留核对值，不写入页面或日志。"""
    if has_request_context():
        request.environ.setdefault('yl.checkin_owner', (pair.id, pair.caregiver_id, pair.member_id, pair.short_code))


def _checkin_current(pair, *, lock=False):
    from services.user._helpers import _active_care_pairs

    owner = (pair.id, pair.caregiver_id, pair.member_id, pair.short_code)
    expected = request.environ.get('yl.checkin_owner', owner) if has_request_context() else owner
    query = _active_care_pairs().filter_by(id=expected[0]).populate_existing()
    current = (query.with_for_update() if lock else query).first()
    return bool(current and expected == (current.id, current.caregiver_id, current.member_id, current.short_code))


def _build_action_context(pair, status_date):
    _remember_checkin(pair)
    scope = plan_scope(pair)
    if has_request_context():
        request.environ['yl.plan_scope'] = scope
    location = family_weather_location(pair)
    if not location:
        if not _checkin_current(pair, lock=True):
            return None, [], [], None, None, None, []
        return _get_or_create_daily_status(pair, status_date, None), [], [], None, None, None, []
    try:
        weather_data, _ = get_weather_with_cache(location)
        weather_data = family_weather(weather_data, utcnow())
    except Exception:
        logger.warning('行动页暂时无法读取县级天气')
        weather_data = None
    try:
        raw_resources = active_cooling_resources_query(community_code=pair.community_code).all()
        resources = filter_and_sort_cooling_resources(raw_resources, now=utcnow())
    except Exception:
        db.session.rollback()
        logger.warning('行动页暂时无法核对避暑资源')
        resources = []
    checked = utcnow()
    weather_data = weather_data or {}
    expires = weather_expiry(weather_data, checked)
    heat_result, risk_label, risk_reasons = {}, None, []
    if _heat_risk_weather_is_ready(weather_data):
        try:
            streak = get_consecutive_hot_days(
                location, today_max=weather_data.get('temperature_max'), weather_data=weather_data,
            )
        except Exception:
            db.session.rollback()
            streak = None
        try:
            heat_service = HeatActionService()
            heat_result = heat_service.calculate_heat_risk(weather_data, consecutive_hot_days=streak)
            risk_label = HEAT_RISK_LABELS.get(heat_result.get('risk_level'))
            if risk_label:
                risk_reasons = heat_service.build_risk_reasons(heat_result)
        except Exception:
            db.session.rollback()
            logger.warning('行动页暂时不能计算天气分层')
            heat_result, risk_label = {}, None
    # 网络和历史读取可能很慢。写入日记录前重读位置，不能将旧等级带给新地点。
    if not _checkin_current(pair, lock=True):
        return None, [], [], None, None, None, []
    if scope != plan_scope(pair) or not family_weather_location(pair):
        return _get_or_create_daily_status(pair, status_date, None), [], [], None, None, None, []
    now = utcnow()
    if now < checked or now >= expires or today_local() != status_date:
        heat_result, risk_label, risk_reasons, weather_data = {}, None, [], {}
    else:
        heat_signal, outdoor = heat_notice(weather_data, at=now), outdoor_notices(weather_data, at=now)
        if risk_label or heat_signal or any(outdoor.values()):
            heat_result = dict(heat_result or {}) if risk_label else {
                'status': 'unavailable', 'risk_score': None, 'risk_level': 'unavailable',
            }
            heat_result.update(heat_notice=heat_signal, outdoor_notices=outdoor,
                               action_window=weather_window(weather_data, now))
    status = _get_or_create_daily_status(pair, status_date, risk_label)
    actions = _action_plan(risk_label, weather_data=weather_data, heat_result=heat_result) if risk_label else []
    if not risk_label:
        weather_data = None
        heat_result = heat_result or None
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
    understood_action=None,
    select_action=None,
    state_action=None,
    focus_debrief=False,
    help_event=None,
):
    from services.user._helpers import _build_recent_series

    channel = _action_channel(token)
    if pair and help_event is None and not _checkin_current(pair):
        return _invalid_plan()
    if pair and help_event is None:
        record_seen(pair, channel)
    day = help_event.local_date if help_event is not None else None
    snapshot = help_snapshot(pair, day, event=help_event) if pair else {}
    if help_event is not None and not snapshot.get('ok'):
        flash('求助已记录，状态已变化。请直接打电话核对本次求助。', 'warning')
    state = snapshot.get('state', {})
    if pair and not _checkin_current(pair):
        return _invalid_plan()
    in_scope = bool(family_weather_location(pair))
    same_scope = in_scope and request.environ.get('yl.plan_scope') == plan_scope(pair)
    recent_series = _build_recent_series(
        pair.id, end_date=today_local(), risk_community=pair.community_code if same_scope else None,
    ) if pair else []
    now = utcnow()
    window = (heat_result or {}).get('action_window')
    if not same_scope:
        resources = []
    if not same_scope or not window or not window['now'] <= ceil(now.timestamp() * 1000) < window['until']:
        actions, weather_data, heat_result, risk_label, risk_reasons = [], None, None, None, []
        window = weather_window({}, now)
    # 发出新清单后，不能通过删去凭据或先浏览无清单的求助回执退回旧表单。
    if pair and actions:
        session[_PLAN_SESSION] = True
    return render_template(
        'action_checkin.html',
        stage='respond',
        pair=pair,
        county_reference=in_scope,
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
        understood_action=understood_action,
        select_action=select_action,
        state_action=state_action,
        today_state=state,
        help_ref=snapshot.get('help_ref'),
        help_day=snapshot.get('day'),
        action_window=window,
        plan_ref=bind_plan(pair, actions, window) if pair else None,
        debrief_options=DEBRIEF_OPTIONS,
        focus_debrief=focus_debrief
    )


def _resolve_action_routes(token=None, confirm_action=None, help_action=None, debrief_action=None):
    # 短码入口没有路径令牌，仍须给每只表单一个有效地址。
    routes = {
        'confirm_action': url_for('public.action_confirm'),
        'help_action': url_for('public.action_help'),
        'debrief_action': url_for('public.action_debrief'),
        'understood_action': url_for('public.action_understood'),
        'select_action': url_for('public.action_select'),
        'state_action': url_for('public.action_state'),
    }
    if token:
        routes['token'] = token
        routes['confirm_action'] = url_for('public.elder_token_checkin', token=token)
        routes['help_action'] = url_for('public.elder_token_help', token=token)
        routes['debrief_action'] = url_for('public.elder_token_debrief', token=token)
        routes['understood_action'] = url_for('public.elder_token_understood', token=token)
        routes['select_action'] = url_for('public.elder_token_select', token=token)
        routes['state_action'] = url_for('public.elder_token_state', token=token)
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
                    flash('短码不对或链接已失效，请让家人重新发一个。', 'error')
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
    if token and short_code:
        pair, error = _resolve_pair(short_code.replace(' ', '').strip(), token)
        if pair and not error:
            session['pair_session_id'] = pair.id
            session['pair_session_code'] = pair.short_code
            pair.last_active_at = utcnow()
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
    if link.expires_at and ensure_utc_aware(link.expires_at) <= utcnow():
        return False
    if not verify_pair_token(token, link.token_hash):
        return False
    if pair and link.pair_id and link.pair_id != pair.id:
        return False
    return True


def _authorize_pair_action_write(pair, short_code, token):
    """授权 confirm/help/debrief 写库：须 lookup session 绑定，或有效 token 绑定。

    禁止冷请求仅凭 short_code 写 confirmed_at / help_flag / debrief。
    """
    if not pair:
        return False
    short_code = (short_code or '').replace(' ', '').strip()
    session_pair_id = session.get('pair_session_id')
    session_pair_code = session.get('pair_session_code')
    if pair.status != 'active' or short_code != pair.short_code:
        return False
    if not _pair_short_code_is_valid(pair):
        return _validate_pair_action_token(pair, short_code, token)
    # 路径一：lookup 成功写入的 pair_session 与当前 pair、短码一致
    if session_pair_id is not None and session_pair_code:
        try:
            same_pair = int(session_pair_id) == int(pair.id)
        except (TypeError, ValueError):
            same_pair = session_pair_id == pair.id
        if same_pair and session_pair_code == short_code:
            return True
    # 路径二：有效 PairActionToken / PairLink token 绑定
    token = (token or '').strip()
    if token and _validate_pair_token_binding(pair, short_code, token):
        return True
    return False


_PLAN_SESSION = 'family_plan_v1'


def _invalid_plan():
    db.session.rollback()
    if _wants_json_action():
        return jsonify(ok=False, error='plan_changed'), 409
    flash('本次没有记下。清单或时间已变化，请重新打开行动页核对。需要帮助时请直接联系家人。', 'warning')
    return redirect(url_for('public.action_check'), code=303)


def _submitted_plan(payload):
    refs = request.form.getlist('plan_ref')
    if 'plan_ref' in payload:
        refs.append(payload['plan_ref'])
    if not refs and not session.get(_PLAN_SESSION):
        return None
    return refs[0] if len(refs) == 1 and type(refs[0]) is str else ''


def _handle_action_confirm(token=None, confirm_action=None, debrief_action=None):
    authorized, error_response, status_code = _authorize_action_or_redirect(token=token)
    if error_response is not None:
        return error_response if status_code is None else (error_response, status_code)
    pair, token, short_code = authorized
    status_date = today_local()
    payload = _action_payload()
    ref = _submitted_plan(payload)
    submitted = submitted_actions(request.form, payload)
    if submitted is None or request.is_json and not isinstance(request.get_json(silent=True), dict):
        return _invalid_plan()
    context = None
    if ref is None:
        # 旧表单没有清单凭据。兼容当日首次展示和当前两套固定选项，不把未识别的输入当作空自报。
        context = _build_action_context(pair, status_date)
    channel = _action_channel(token)
    try:
        lock_checkin_pair(pair)
        if not _checkin_current(pair) or not _authorize_pair_action_write(pair, short_code, token):
            return _invalid_plan()
        now = utcnow()
        if now.astimezone(LOCAL).date() != status_date:
            return _invalid_plan()
        if ref is not None:
            allowed = read_plan(pair, ref, now)
            explicit = not request.is_json or payload.get('actions_done') == []
            if (allowed is None or not set(submitted) <= allowed or (not submitted and (allowed or not explicit))
                    or (submitted and not family_weather_location(pair))):
                return _invalid_plan()
            actions_done = submitted
        else:
            status, actions, _, weather_data, heat_result, _, _ = context
            if status is None or request.environ.get('yl.plan_scope', plan_scope(pair)) != plan_scope(pair):
                return _invalid_plan()
            allowed = action_ids(actions)
            if status.community_code == pair.community_code and status.risk_level and family_weather_location(pair):
                allowed |= action_ids(_action_plan(status.risk_level, weather_data=weather_data, heat_result=heat_result))
                allowed |= action_ids(_action_plan(status.risk_level))
            actions_done = [k for k in submitted if k in allowed]
            if submitted and (not actions_done or not family_weather_location(pair)):
                return _invalid_plan()
            if not submitted and (actions or (request.is_json and payload.get('actions_done') != [])):
                return _invalid_plan()
        record_checkin_items(pair, channel, actions_done, status_date, now)
    except InvalidTransition as exc:
        db.session.rollback()
        return exc.to_response()
    log_usage_event(
        'checkin_confirmed',
        user_id=pair.caregiver_id,
        pair_id=pair.id,
        member_id=getattr(pair, 'member_id', None),
        source='web',
        meta={'actions_done_count': len(actions_done)},
    )
    _refresh_community_daily(pair.community_code, status_date)
    if _wants_json_action():
        return jsonify({'ok': True, 'state': _json_state(pair), 'actions_done_count': len(actions_done)})
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = (
        context or _build_action_context(pair, status_date)
    )
    flash('已记录今日完成情况。', 'success')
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


def _handle_action_help(token=None, confirm_action=None, debrief_action=None):
    authorized, error_response, status_code = _authorize_action_or_redirect(token=token)
    if error_response is not None:
        return error_response if status_code is None else (error_response, status_code)
    pair, token, _short_code = authorized
    # 求助不依赖天气、打分或避暑点，也不把一次重试记成两次送达。
    channel = _action_channel(token)
    try:
        event = record_page_help(pair, channel)
    except InvalidTransition as exc:
        db.session.rollback()
        return exc.to_response()
    status_date = event.local_date
    try:
        if getattr(event, 'was_created', True):
            _notify_help_requested(pair)
    except Exception:
        db.session.rollback()
        logger.warning('求助已记录，通知流程异常')
    try:
        if getattr(event, 'was_created', True):
            log_usage_event(
                'help_flagged',
                user_id=pair.caregiver_id,
                pair_id=pair.id,
                member_id=getattr(pair, 'member_id', None),
                source='web',
                meta={'relay_stage': 'caregiver'},
            )
        _refresh_community_daily(pair.community_code, status_date)
    except Exception:
        db.session.rollback()
        logger.warning('求助已记录，汇总暂不可用')
    message = '已记录求助。请查看家属确认状态。如需立即帮助，请直接打电话联系。'
    if _wants_json_action():
        return help_response(pair, event=event, message=message)
    status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
    action_routes = _resolve_action_routes(token=token, confirm_action=confirm_action, debrief_action=debrief_action)
    return _render_action_page(
        pair,
        status,
        actions=[],
        resources=[],
        weather_data=None,
        heat_result=None,
        risk_label=None,
        risk_reasons=[],
        help_event=event,
        **action_routes
    )


def _authorize_action_or_redirect(token=None):
    if _short_code_is_locked():
        if _wants_json_action():
            return None, jsonify({'error': 'locked'}), 429
        flash('尝试次数过多，请稍后再试。', 'error')
        return None, redirect(url_for('public.action_check')), None
    # JSON 和普通表单共用绑定流程。冲突对象、非字符串和被截断的输入均不绑定。
    payload = _action_payload()
    codes = request.form.getlist('short_code') + request.args.getlist('short_code')
    tokens = request.form.getlist('token') + request.args.getlist('token')
    if 'short_code' in payload:
        codes.append(payload['short_code'])
    if 'token' in payload:
        tokens.append(payload['token'])
    route = (request.view_args or {}).get('token') or token
    if route:
        tokens.append(route)
    valid_code = len(codes) == 1 and isinstance(codes[0], str) and len(codes[0]) <= 12
    valid_token = (all(isinstance(t, str) and len(t) <= 200 for t in tokens)
                   and len({t for t in tokens if t}) <= 1)
    if not valid_code or not valid_token:
        _record_short_code_failure()
        if _wants_json_action() or request.method == 'GET':
            return None, jsonify({'error': 'invalid_binding'}), 400
        flash('请重新核对绑定和短码。', 'error')
        return None, redirect(url_for('public.action_check')), None
    short_code = codes[0].replace(' ', '').strip()
    token = next((t for t in tokens if t), None)
    pair = _resolve_pair_from_session_or_code(short_code, token=token)
    if not pair:
        _record_short_code_failure()
        if _wants_json_action() or request.method == 'GET':
            return None, jsonify({'error': 'unauthorized'}), 400
        flash('短码无效或已失效', 'error')
        return None, redirect(url_for('public.action_check')), None
    _remember_checkin(pair)
    if not _checkin_current(pair) or not _authorize_pair_action_write(pair, short_code, token):
        _record_short_code_failure()
        if _wants_json_action() or request.method == 'GET':
            return None, jsonify({'error': 'unauthorized'}), 400
        flash('请先校验短码或使用完整链接', 'error')
        return None, redirect(url_for('public.action_check')), None
    _clear_short_code_failures()
    return (pair, token, short_code), None, None


def _handle_action_understood(token=None, confirm_action=None, debrief_action=None):
    authorized, error_response, status_code = _authorize_action_or_redirect(token=token)
    if error_response is not None:
        return error_response if status_code is None else (error_response, status_code)
    pair, token, _short_code = authorized
    channel = _action_channel(token)
    try:
        event = record_event(pair, 'understood', 'elder', channel)
    except InvalidTransition as exc:
        db.session.rollback()
        return exc.to_response()
    _refresh_community_daily(pair.community_code, today_local())
    if _wants_json_action():
        return jsonify({'ok': True, 'event_id': event.id, 'state': _json_state(pair), 'teachback': True})
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, today_local()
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
        **action_routes
    )


def _handle_action_select(token=None, confirm_action=None, debrief_action=None):
    authorized, error_response, status_code = _authorize_action_or_redirect(token=token)
    if error_response is not None:
        return error_response if status_code is None else (error_response, status_code)
    pair, token, _short_code = authorized
    payload = _action_payload()
    action_id = selected_code(request.form, payload)
    if action_id is None:
        return jsonify({'ok': False, 'error': 'invalid_action'}), 400
    channel = _action_channel(token)
    ref = _submitted_plan(payload)
    try:
        lock_checkin_pair(pair)
        if not _checkin_current(pair) or not _authorize_pair_action_write(pair, _short_code, token):
            return _invalid_plan()
        now = utcnow()
        if ref is not None:
            choices = read_plan(pair, ref, now)
            if choices is None or action_id != 'undecided' and action_id not in choices:
                return _invalid_plan()
        if action_id != 'undecided' and not family_weather_location(pair):
            return _invalid_plan()
        event = record_event(
            pair,
            'action_selected',
            'elder',
            channel,
            action_id=action_id,
            now=now, expected_day=now.astimezone(LOCAL).date(),
            meta={'teachback_action_id': action_id},
        )
    except InvalidTransition as exc:
        db.session.rollback()
        return exc.to_response()
    if _wants_json_action():
        return jsonify({'ok': True, 'event_id': event.id, 'state': _json_state(pair), 'action_id': action_id})
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, today_local()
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
        **action_routes
    )


def _handle_action_state(token=None):
    authorized, error_response, status_code = _authorize_action_or_redirect(token=token)
    if error_response is not None:
        return error_response if status_code is None else (error_response, status_code)
    pair, _token, _short_code = authorized
    return help_response(pair)


def _handle_action_debrief(token=None, confirm_action=None, debrief_action=None, focus_debrief=False):
    authorized, error_response, status_code = _authorize_action_or_redirect(token=token)
    if error_response is not None:
        return error_response if status_code is None else (error_response, status_code)
    pair, token, _short_code = authorized
    status_date = today_local()
    answers = debrief_answers(request.form)
    if answers is None:
        if _wants_json_action():
            return jsonify({'ok': False, 'error': 'invalid_options'}), 400
        flash('没有保存。请至少选择一项，选择题中不要填写个人信息。', 'error')
        return redirect(url_for('public.action_check'))
    q1, q2, q3, difficulty = (answers[k] for k in ('question_1', 'question_2', 'question_3', 'difficulty'))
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
    # 授权通过后清零短码失败计数，再写库
    _clear_short_code_failures()
    db.session.commit()
    log_usage_event(
        'feedback_submitted',
        user_id=pair.caregiver_id,
        pair_id=pair.id,
        member_id=getattr(pair, 'member_id', None),
        source='web',
        meta={'optin': bool(optin)},
    )
    _refresh_community_daily(pair.community_code, status_date)
    flash('已记下。如需帮助，请点“做不到，需要帮助”，并直接给家人打电话。' if q3 == '需要' else '事后记录已提交，谢谢。', 'success')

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
    caregiver_next = default_caregiver_next
    community_next = url_for('user.community_dashboard')

    if is_guest:
        caregiver_target = url_for('public.register')
        caregiver_action_label = '注册开启照护'
        caregiver_requires_login = False
    elif is_real_user:
        caregiver_target = caregiver_next
        caregiver_action_label = '进入照护工作台'
        caregiver_requires_login = False
    else:
        caregiver_target = url_for('public.login', next=default_caregiver_next)
        caregiver_action_label = '进入照护工作台'
        caregiver_requires_login = True

    if is_real_user:
        if role in ('community', 'admin'):
            community_target = community_next
            community_action_label = '进入社区看板'
        else:
            community_target = url_for('user.community_risk')
            community_action_label = '查看社区风险'
        community_requires_login = False
    elif is_guest:
        community_target = url_for('user.community_risk')
        community_action_label = '查看社区风险'
        community_requires_login = False
    else:
        # 新注册家庭账号无社区工作台权限，匿名入口先落到可访问的风险页。
        community_target = url_for(
            'public.login',
            next=url_for('user.community_risk'),
        )
        community_action_label = '登录后查看社区风险'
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
            user.last_login = utcnow()
            db.session.commit()
            # 正式登录前清理游客资料与匿名行动授权，再写入正式身份。
            _clear_identity_session_state()
            login_user(
                user,
                remember=remember_flag,
                duration=timedelta(days=30) if remember_flag else None,
            )
            logger.info("用户登录成功: %s", username)

            safe_next = _safe_next_url(next_url)
            if safe_next:
                return redirect(safe_next)

            # 没有显式 next 时，让每种角色直达自己的主工作台。
            return redirect(url_for(_role_landing_endpoint(user.role)))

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
    if current_user.is_authenticated and not is_guest_user(current_user):
        return redirect(url_for(_role_landing_endpoint(getattr(current_user, 'role', None))))

    if request.method == 'POST':
        form_data = _registration_form_data()

        # 验证用户名
        valid, result = validate_username(request.form.get('username'))
        if not valid:
            flash(result, 'error')
            return _render_register(form_data)
        username = result

        # 验证密码
        password_raw = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        valid, result = validate_password(password_raw)
        if not valid:
            flash(result, 'error')
            return _render_register(form_data)
        password = result
        if password != confirm_password:
            flash('两次输入的密码不一致', 'error')
            return _render_register(form_data)

        # 验证邮箱
        valid, result = validate_email(request.form.get('email'))
        if not valid:
            flash(result, 'error')
            return _render_register(form_data)
        email = result

        # 验证年龄
        valid, result = validate_age(request.form.get('age'))
        if not valid:
            flash(result, 'error')
            return _render_register(form_data)
        age = result

        # 验证性别
        valid, result = validate_gender(request.form.get('gender'))
        if not valid:
            flash(result, 'error')
            return _render_register(form_data)
        gender = result

        # 社区信息
        community = sanitize_input(request.form.get('community'), max_length=100)

        # 检查用户名是否已存在
        if User.query.filter_by(username=username).first():
            flash('用户名已存在', 'error')
            return _render_register(form_data)

        # 检查邮箱是否已存在
        if email and User.query.filter(db.func.lower(User.email) == email.lower()).first():
            flash('邮箱已被注册', 'error')
            return _render_register(form_data)

        user = User(
            username=username,
            email=email,
            age=age,
            gender=gender,
            community=community,
            role='caregiver',
            last_login=utcnow(),
        )
        user.set_password(password)

        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            # 预检查与提交之间仍可能出现唯一键竞争，以数据库约束为准。
            db.session.rollback()
            flash('用户名或邮箱已被注册，请更换后重试', 'error')
            return _render_register(form_data)

        logger.info("新用户注册: %s", username)
        # 用户落库成功后再切换会话，避免失败时丢失当前游客体验。
        _clear_identity_session_state()
        login_user(user)
        flash('注册成功，已进入照护工作台', 'success')
        return redirect(url_for('user.pair_management'))

    return _render_register()


def render_cooling_resources_page(community, resource_type, has_ac_raw, is_accessible_raw, open_only):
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
    if is_live_observational_weather(cooling_weather):
        outdoor_temp = cooling_weather.get('temperature')

    query = active_cooling_resources_query()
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

    now = utcnow()
    resources = filter_and_sort_cooling_resources(query.all(), now=now)
    resource_cards = present_cooling_cards(resources, now)
    all_resources = filter_and_sort_cooling_resources(
        active_cooling_resources_query().all(),
        now=now,
    )
    communities = sorted({item.community_code for item in all_resources if item.community_code})
    resource_types = sorted({item.resource_type for item in all_resources if item.resource_type})
    grouped = {}
    map_points = []
    for card in resource_cards:
        grouped.setdefault(card.community_code or '未标注社区', []).append(card)
        if card.latitude is not None and card.longitude is not None:
            map_points.append({
                'name': card.name,
                'community': card.community_code,
                'type': card.resource_type,
                'address': card.address_hint,
                'open_hours': card.open_hours,
                'has_ac': bool(card.has_ac),
                'is_accessible': bool(card.is_accessible),
                'lat': card.latitude,
                'lng': card.longitude
            })

    amap_key = current_app.config.get('AMAP_KEY')
    amap_security_js_code = current_app.config.get('AMAP_SECURITY_JS_CODE')
    return render_template(
        'cooling.html',
        resource_cards=resource_cards,
        resources_by_community=grouped,
        total=len(resource_cards),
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
        cooling_weather_source=weather_source_label(cooling_weather),
        outdoor_temp=outdoor_temp
    )


def render_public_risk_page(location):
    """仅对能核对的都昌公共范围展示县点，不回显或外传任意位置参数。"""
    from flask import make_response
    from core.hourly_reference_points import POINTS
    from services.warning_service import reference_location

    requested = (location or DEFAULT_CITY_LABEL).strip()
    town = next((p.name for p in POINTS.values() if p.name == requested), None)
    in_scope = (len(request.args.getlist('location')) <= 1 and requested != '其他村庄'
                and (reference_location(requested) or bool(town)))
    label = DEFAULT_CITY_LABEL if in_scope else None
    weather_data = {}
    started = utcnow()
    if in_scope:
        try:
            raw, _ = get_weather_with_cache(label)
            weather_data = family_weather(raw, utcnow())
        except Exception:
            db.session.rollback()
            logger.warning('公开行动页暂时无法核实天气')
    checked = utcnow()
    expires = weather_expiry(weather_data, checked)
    heat_result, risk_label, reasons, actions = {}, None, [], []
    if _heat_risk_weather_is_ready(weather_data):
        try:
            streak = get_consecutive_hot_days(
                label, today_max=weather_data.get('temperature_max'), weather_data=weather_data,
            )
        except Exception:
            db.session.rollback()
            streak = None
        service = HeatActionService()
        heat_result = service.calculate_heat_risk(weather_data, consecutive_hot_days=streak)
        risk_label = HEAT_RISK_LABELS.get(heat_result.get('risk_level'))
        if risk_label:
            reasons = service.build_risk_reasons(heat_result)
            actions = _action_plan(risk_label, weather_data=weather_data, heat_result=heat_result)
    now = utcnow()
    if (not started <= checked <= now < expires
            or started.astimezone(LOCAL).date() != now.astimezone(LOCAL).date()):
        weather_data, heat_result, risk_label, reasons, actions = {}, {}, None, [], []
    signals = heat_notice(weather_data, at=now)
    outdoor = outdoor_notices(weather_data, at=now)
    window = weather_window(weather_data, now) if (risk_label or signals or outdoor) else None
    response = make_response(render_template(
        'risk.html',
        location=label, in_scope=in_scope, weather_source_city=label,
        weather_source_label=weather_source_label(weather_data),
        weather=weather_data if risk_label else None,
        heat_result=heat_result if risk_label else None,
        risk_label=risk_label, actions=actions, risk_reasons=reasons, action_window=window,
        heat_notice=signals, outdoor_notices=outdoor,
    ))
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def handle_guest_login(next_url=None):
    if current_user.is_authenticated and not is_guest_user(current_user):
        return redirect(url_for(_role_landing_endpoint(getattr(current_user, 'role', None))))

    session['guest_profile'] = {
        'username': '游客',
        'age': None,
        'gender': '未知',
        'community': DEFAULT_CITY_LABEL,
        'has_chronic_disease': False,
        'chronic_diseases': None
    }
    session.pop('guest_assessment', None)
    existing_guest_id = session.get('guest_id')
    # 复用已有游客 ID，减少频繁轮换带来的标识面扩大，有助于降低滥用绕过空间。
    if (
        isinstance(existing_guest_id, str)
        and existing_guest_id.startswith(GUEST_ID_PREFIX)
        and len(existing_guest_id) > len(GUEST_ID_PREFIX)
    ):
        guest_id = existing_guest_id
    else:
        guest_id = f"{GUEST_ID_PREFIX}{secrets.token_urlsafe(12)}"
    session['guest_id'] = guest_id
    guest_user = GuestUser(guest_id, session['guest_profile'])
    login_user(guest_user)
    flash('已进入游客模式（数据不会保存）', 'success')
    safe_next = _safe_next_url(next_url)
    return redirect(safe_next or url_for('user.user_dashboard'))


def handle_logout():
    # 退出后清除身份资料与行动授权，避免共享浏览器继续写入上一位长者状态。
    _clear_identity_session_state()
    logout_user()
    return redirect(url_for('public.index'))
