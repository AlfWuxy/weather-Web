# -*- coding: utf-8 -*-
"""Public-facing business logic extracted from blueprints."""
import json
import logging
import math
import secrets
from contextlib import contextmanager
from datetime import timedelta
from urllib.parse import urlparse

from flask import (
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import current_user, login_user, logout_user
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.exceptions import MethodNotAllowed, NotFound
from werkzeug.routing import RequestRedirect
from werkzeug.security import check_password_hash, generate_password_hash

from core.constants import DEFAULT_CITY_LABEL, GUEST_ID_PREFIX
from core.action_codes import DEBRIEF_QUESTIONS, debrief_answers
from core.extensions import db
from core.security import (
    generate_csrf_token,
    hash_identifier,
    hash_pair_token,
    hash_short_code,
    rate_limit_key,
    reserve_registration_processed_quota,
    verify_pair_token,
)
from core.time_utils import today_local, utcnow, ensure_utc_aware
from core.weather import (
    get_consecutive_hot_days,
    get_weather_with_cache,
    is_heat_action_weather_ready,
    is_live_observational_weather,
    is_qweather_online_weather,
    normalize_location_name,
    weather_source_label,
)
from core.guest import GuestUser, guest_experience_error_response, is_guest_user
from core.db_models import (
    Community,
    CoolingResource,
    DailyStatus,
    MiniProgramIdentity,
    Pair,
    PairActionToken,
    PairLink,
    ShortCodeAttempt,
    User
)
from services.care_action_service import (
    get_or_create_daily_status,
    is_effective_confirmation,
    stage_confirm_action,
    stage_debrief_action,
    stage_help_action,
)
from services.community_daily_service import (
    refresh_community_daily as _refresh_community_daily,
    refresh_community_daily_best_effort as _refresh_community_daily_best_effort,
)
from services.heat_action_service import HeatActionService
from services.heat_risk_labels import HEAT_RISK_LABELS, heat_risk_rank as _risk_level_value
from services.cooling_service import (
    FEEDBACK_LABELS, compute_verify_status, feedback_context,
    present_cooling_cards, resolve_feedback_actor,
)
from services.public_weather_presenter import beijing_weather_time, public_official_alerts, configured_miniprogram_qr
from services.guest_experience import (
    GuestExperienceError,
    delete_experience,
    get_experience,
)
from services.miniprogram_service import get_bootstrap_payload
from services.cross_platform_identity import (
    AccountLinkError,
    create_account_link_challenge,
    is_reserved_internal_username,
    normalize_phone,
)
from services.user.owner_write_guard import OwnerInactiveError, owner_write_guard
from utils.parsers import parse_bool, parse_float
from utils.audit_log import log_security_event
from utils.database import atomic_transaction
from utils.validators import (
    validate_username,
    validate_password,
    validate_password_confirmation,
    validate_email,
    validate_age,
    validate_gender,
    sanitize_input
)

logger = logging.getLogger(__name__)
_DUMMY_LOGIN_PASSWORD_HASH = generate_password_hash(
    "yilao-login-dummy-password-check"
)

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
FORMAL_WEB_ACTION_READ_ONLY_MESSAGE = (
    '微信正式版的网页家庭行动页仅供查看。请在微信小程序中登录后完成确认、求助或复盘。'
)

_HEAT_RISK_WEATHER_FIELDS = (
    'temperature',
    'temperature_max',
    'temperature_min',
    'humidity',
)
COOLING_MAP_CENTER_LATITUDE = 29.27
COOLING_MAP_CENTER_LONGITUDE = 116.20
COOLING_MAP_MAX_DISTANCE_KM = 80.0


def _heat_risk_weather_is_ready(weather_data):
    """基础温湿热展示接受新鲜可信的和风或 Open-Meteo 实况。"""
    if not is_heat_action_weather_ready(weather_data):
        return False
    values = [parse_float(weather_data.get(field)) for field in _HEAT_RISK_WEATHER_FIELDS]
    return all(value is not None and math.isfinite(value) for value in values)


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


def _formal_web_actions_are_read_only():
    """正式微信运行态关闭网页家庭行动写入口。"""
    return bool(current_app.config.get('WECHAT_FORMAL_RUNTIME', False))


def _reject_formal_web_action_write():
    """在读取表单、解析 Pair 或触发数据库写入前统一拒绝网页动作。"""
    if not _formal_web_actions_are_read_only():
        return None
    flash(FORMAL_WEB_ACTION_READ_ONLY_MESSAGE, 'warning')
    return redirect(url_for('public.action_check'), code=303)


def _safe_next_url(next_url):
    if not next_url:
        return None
    if '\r' in next_url or '\n' in next_url:
        return None
    try:
        parsed = urlparse(next_url)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or parsed.params or parsed.fragment:
        return None
    if not next_url.startswith('/'):
        return None
    if next_url.startswith(("//", "\\\\", "/\\")):
        return None
    if parsed.path == '/logout':
        # 登录跳转目标不能进入退出流程，避免登录后立即再次要求退出。
        return None
    adapter = current_app.url_map.bind_to_environ(request.environ)
    for method in ('GET', 'HEAD'):
        try:
            adapter.match(parsed.path, method=method)
            return next_url
        except MethodNotAllowed:
            continue
        except (NotFound, RequestRedirect):
            return None
    return None


def _role_landing_endpoint(role):
    """返回正式账号在网页端的默认工作入口。"""
    return {
        'admin': 'admin.admin_dashboard',
        'community': 'user.community_dashboard',
        'caregiver': 'user.pair_management',
        'user': 'user.pair_management',
    }.get(role, 'user.user_dashboard')


def _configured_location_suggestions():
    """读取地点建议，不把配置坐标误写成已核验社区主数据。"""
    configured = current_app.config.get('COMMUNITY_COORDS_GCJ') or {}
    if not isinstance(configured, dict):
        return []
    return list(configured)


def _short_code_guard_config():
    max_failures = current_app.config.get('SHORT_CODE_FAIL_MAX', 5)
    window_minutes = current_app.config.get('SHORT_CODE_FAIL_WINDOW_MINUTES', 30)
    lock_minutes = current_app.config.get('SHORT_CODE_LOCK_MINUTES', 30)
    return max_failures, window_minutes, lock_minutes


def _normalize_login_identifier(username):
    normalized = (str(username or '')).strip().lower()
    return normalized


def _find_user_by_username(identifier):
    """优先精确匹配，兼容唯一的大小写不敏感历史用户名。"""
    username = (str(identifier or '')).strip()
    exact_user = User.query.filter(
        User.deleted_at.is_(None),
        User.username == username,
    ).first()
    if exact_user is not None:
        return exact_user

    candidates = User.query.filter(
        User.deleted_at.is_(None),
        db.func.lower(User.username) == _normalize_login_identifier(username),
    ).limit(2).all()
    if len(candidates) == 1:
        return candidates[0]
    return None


def _login_attempt_subject(user, identifier):
    """已知账号统一按 user_id 锁定，未知输入只使用不可逆摘要。"""
    if user is not None and getattr(user, 'id', None) is not None:
        return f'user:{int(user.id)}'
    normalized = _normalize_login_identifier(identifier)
    if not normalized:
        return None
    return f'identifier:{hash_identifier(normalized)}'


def _login_lockout_key(subject):
    if not subject:
        return None
    return f'login_failures:{hash_identifier(subject)}'


def _login_attempt_key_hash(subject):
    """按账号主体生成数据库失败计数键，任何外部标识都不明文落库。"""
    if not subject:
        return None
    return hash_identifier(f"login:{subject}")


def _get_login_attempt_record(subject):
    key_hash = _login_attempt_key_hash(subject)
    if not key_hash:
        return None
    attempt = ShortCodeAttempt.query.filter_by(key_hash=key_hash).order_by(ShortCodeAttempt.id.desc()).first()
    if attempt is None:
        attempt = ShortCodeAttempt(key_hash=key_hash, failed_count=0)
        db.session.add(attempt)
    return attempt


def _get_login_lock_state_from_db(subject, max_failures, lockout_seconds):
    """Redis 不可用时，使用数据库兜底登录锁定。"""
    attempt = _get_login_attempt_record(subject)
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


def _record_login_failure_db(subject, max_failures, lockout_seconds):
    attempt = _get_login_attempt_record(subject)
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


def _clear_login_failures_db(subject):
    attempt = _get_login_attempt_record(subject)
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


def _action_plan(risk_label):
    if risk_label not in HEAT_RISK_LABELS.values():
        return []
    if risk_label == '极高':
        return [
            {'id': 'stay_cool', 'title': '留在有降温条件的室内', 'detail': '尽量避免外出，保持室内通风降温。'},
            {'id': 'contact_now', 'title': '立即联系照护人/邻里', 'detail': '提前告知今日风险与行动安排。'},
            {'id': 'cooling_center', 'title': '条件不足时优先去避暑点', 'detail': '优先选择就近、开放的避暑场所。'}
        ]
    if risk_label == '高风险':
        return [
            {'id': 'stay_indoor', 'title': '尽量待在阴凉通风处', 'detail': '避开正午高温时段外出。'},
            {'id': 'hydrate', 'title': '少量多次补水', 'detail': '身边备好水或淡盐饮品。'},
            {'id': 'check_in', 'title': '安排每日确认', 'detail': '与家人/邻里保持联系。'}
        ]
    if risk_label == '中风险':
        return [
            {'id': 'avoid_sun', 'title': '减少连续暴晒', 'detail': '户外活动分段进行。'},
            {'id': 'cooling', 'title': '准备降温物品', 'detail': '风扇、湿毛巾或遮阳物品。'},
            {'id': 'watch_signs', 'title': '关注体感变化', 'detail': '感到不适及时休息。'}
        ]
    return [
        {'id': 'water', 'title': '规律补水', 'detail': '保持日常饮水习惯。'},
        {'id': 'ventilate', 'title': '室内通风', 'detail': '早晚开窗换气。'},
        {'id': 'shade', 'title': '适度遮阳', 'detail': '外出注意遮阳防晒。'}
    ]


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
    if link.expires_at and ensure_utc_aware(link.expires_at) < utcnow():
        with atomic_transaction():
            link.status = 'expired'
        return None, '短码已过期，请让家人重新发一个'
    # 防止重复赎回
    if link.redeemed_at:
        return None, '这个短码已经用过了，请让家人重新发一个'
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


def _validate_pair_action_token(pair, short_code, token, mark_used=True):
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
    if mark_used and not record.used_at:
        record.used_at = utcnow()
    return True


def _get_or_create_daily_status(pair, status_date, risk_label):
    return get_or_create_daily_status(pair, status_date, risk_label)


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
            'confirmed': 1 if is_effective_confirmation(status) else 0
        })
    return series


def _build_action_context(pair, status_date):
    snapshot = get_bootstrap_payload()
    resources = CoolingResource.query.filter_by(
        community_code=pair.community_code,
        is_active=True
    ).all()
    risk = snapshot.get('risk') if isinstance(snapshot.get('risk'), dict) else {}
    calculation = risk.get('calculation') if isinstance(risk.get('calculation'), dict) else {}
    stored_heat_result = calculation.get('heat_result')
    stored_risk_reasons = calculation.get('risk_reasons')
    current = snapshot.get('current') if isinstance(snapshot.get('current'), dict) else None
    risk_available = (
        bool(snapshot.get('snapshot_id'))
        and snapshot.get('available') is True
        and snapshot.get('stale') is False
        and is_qweather_online_weather(current)
        and risk.get('available') is True
        and risk.get('score') is not None
        and risk.get('level') in HEAT_RISK_LABELS.values()
        and isinstance(stored_heat_result, dict)
        and isinstance(stored_risk_reasons, list)
    )
    if not risk_available:
        status = _get_or_create_daily_status(pair, status_date, None)
        return status, [], resources, None, None, None, []

    weather_data = current
    heat_result = dict(stored_heat_result)
    risk_label = str(risk.get('level'))
    risk_reasons = list(stored_risk_reasons)
    status = _get_or_create_daily_status(pair, status_date, risk_label)
    actions = snapshot.get('actions') if isinstance(snapshot.get('actions'), list) else []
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
        # 只在首次打开时定位表单，提交后保留页首的保存结果和求助提示。
        focus_debrief=focus_debrief and request.method == 'GET',
        debrief_questions=DEBRIEF_QUESTIONS,
        web_actions_read_only=_formal_web_actions_are_read_only(),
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
    if _formal_web_actions_are_read_only():
        # 正式微信首发不读取短码、不兑换链接，也不创建家庭状态记录。
        return render_template(
            'action_checkin.html',
            stage='lookup',
            short_code='',
            entry_action=entry_action,
            web_actions_read_only=True,
        )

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

        try:
            with _active_pair_write_guard(pair) as locked_pair:
                if locked_pair is None:
                    flash('这个短码已停用，请让家人重新发一个。', 'error')
                    return redirect(url_for('public.action_check'))
                pair = locked_pair
                session['pair_session_id'] = pair.id
                session['pair_session_code'] = pair.short_code
                pair.last_active_at = utcnow()
                _clear_short_code_failures()
                _clear_pair_token()

                status_date = today_local()
                (
                    status,
                    actions,
                    resources,
                    weather_data,
                    heat_result,
                    risk_label,
                    risk_reasons,
                ) = _build_action_context(pair, status_date)
                db.session.commit()
        except OwnerInactiveError:
            flash('照护账号已失效，请联系照护人重新生成。', 'error')
            return redirect(url_for('public.action_check'))
        except (SQLAlchemyError, OSError, RuntimeError, ValueError):
            db.session.rollback()
            logger.exception('短码查询写锁不可用，今日行动页暂未打开')
            flash('今日行动页暂时无法打开，请稍后重试。', 'error')
            return redirect(url_for('public.action_check'))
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


def _resolve_pair_from_session_or_code(short_code, token=None, mark_token_used=True):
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
            and not _validate_pair_action_token(
                pair,
                short_code,
                token,
                mark_used=mark_token_used,
            )
        ):
            return None
    if not pair and short_code:
        short_code_hash = hash_short_code(short_code)
        pair = Pair.query.filter_by(short_code_hash=short_code_hash, status='active').first()
        if (
            pair
            and not _pair_short_code_is_valid(pair)
            and not _validate_pair_action_token(
                pair,
                short_code,
                token,
                mark_used=mark_token_used,
            )
        ):
            return None
    return pair


@contextmanager
def _active_pair_write_guard(pair):
    """锁定账号后重新读取 active Pair，阻断注销或停用后的陈旧写入。"""
    pair_id = int(getattr(pair, 'id', 0) or 0)
    owner_id = int(getattr(pair, 'caregiver_id', 0) or 0)
    if not pair_id or not owner_id:
        raise OwnerInactiveError('pair owner is missing')

    with owner_write_guard(owner_id):
        locked_pair = db.session.execute(
            db.select(Pair)
            .where(
                Pair.id == pair_id,
                Pair.caregiver_id == owner_id,
                Pair.status == 'active',
            )
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        yield locked_pair


def _validate_pair_token_binding(pair, short_code, token):
    """校验 /e/<token>/... 动作与绑定关系。"""
    token = (token or '').strip()
    short_code = (short_code or '').replace(' ', '').strip()
    if not token or not short_code or not pair or pair.status != 'active':
        return False
    owner = db.session.get(User, pair.caregiver_id)
    if not owner or not owner.is_active:
        return False
    if _validate_pair_action_token(pair, short_code, token):
        return True
    short_code_hash = hash_short_code(short_code)
    link = PairLink.query.filter_by(short_code_hash=short_code_hash).order_by(PairLink.id.desc()).first()
    if not link or link.status not in ('active', 'redeemed'):
        return False
    if link.expires_at and ensure_utc_aware(link.expires_at) <= utcnow():
        return False
    if not verify_pair_token(token, link.token_hash):
        return False
    if pair and link.pair_id and link.pair_id != pair.id:
        return False
    return True


def _handle_action_confirm(token=None, confirm_action=None, debrief_action=None):
    formal_rejection = _reject_formal_web_action_write()
    if formal_rejection is not None:
        return formal_rejection

    payload = request.get_json(silent=True) if request.is_json else {}
    payload = payload if isinstance(payload, dict) else {}
    short_code = sanitize_input(request.form.get('short_code') or payload.get('short_code'), max_length=12) or ''
    short_code = short_code.replace(' ', '').strip()
    token = sanitize_input(request.form.get('token') or payload.get('token') or token, max_length=200)
    if not current_user.is_authenticated or is_guest_user(current_user):
        # 只返回可重入 GET；登录会清除旧绑定会话，必须重新校验凭证。
        next_url = (url_for('public.elder_token_entry', token=token, short_code=short_code)
                    if token else url_for('public.action_check', short_code=short_code))
        login_url = url_for('public.login', next=next_url)
        if request.is_json or request.accept_mimetypes.best == 'application/json':
            return jsonify(error='login_required', login_url=login_url,
                           message='请先登录正式账号，再记录做过的事。你可以直接用短码查看和求助。'), 401
        flash('请先登录正式账号，再输入短码，记录做过的事。', 'info')
        return redirect(login_url)
    resolution_token = token or _get_pair_token()
    pair = _resolve_pair_from_session_or_code(
        short_code,
        token=resolution_token,
        mark_token_used=False,
    )
    if not pair:
        flash('短码无效或已失效', 'error')
        return redirect(url_for('public.action_check'))
    try:
        with _active_pair_write_guard(pair) as locked_pair:
            if locked_pair is None:
                flash('绑定已停用，无法记录确认。', 'error')
                return redirect(url_for('public.action_check'))
            pair = locked_pair
            session_bound = (session.get('pair_session_id') == pair.id
                             and session.get('pair_session_code') in (short_code, pair.short_code)
                             and bool(session.get('pair_session_code')))
            owner_bound = current_user.id == pair.caregiver_id
            token_bound = bool(resolution_token and _validate_pair_token_binding(pair, short_code, resolution_token))
            if not (session_bound or owner_bound or token_bound):
                if request.is_json:
                    return jsonify(error='pair_authorization_required'), 403
                flash('请先输入短码，或用家人发来的链接打开“确认和求助”。', 'error')
                return redirect(url_for('public.action_check', short_code=short_code))
            if (token or request.path.startswith('/e/')) and not _validate_pair_token_binding(
                pair, short_code, token
            ):
                flash('短码不对或链接已失效，请让家人重新发一个。', 'error')
                return redirect(url_for('public.action_check'))
            if (
                not _pair_short_code_is_valid(pair)
                and not _validate_pair_action_token(pair, short_code, resolution_token)
            ):
                flash('短码不对或链接已失效，请让家人重新发一个。', 'error')
                return redirect(url_for('public.action_check'))
            status_date = today_local()
            (
                status,
                actions,
                resources,
                weather_data,
                heat_result,
                risk_label,
                risk_reasons,
            ) = _build_action_context(pair, status_date)
            actions_done = payload.get('actions_done', []) if request.is_json else request.form.getlist('actions_done')
            if not isinstance(actions_done, list) or any(not isinstance(value, str) for value in actions_done):
                return jsonify(error='invalid_actions'), 400
            allowed_action_ids = {
                str(item.get('id') or '')
                for item in actions
                if isinstance(item, dict) and item.get('id')
            }
            if not actions_done:
                if request.is_json:
                    return jsonify(error='actions_required', message='请至少选一件你做过的事。'), 400
                flash('请至少选一件你做过的事。需要帮忙可以直接点“我需要帮忙”。' if actions
                      else '今天没有可选的项目，暂时不能确认。需要帮忙可以直接求助。', 'warning')
                return _render_action_page(
                    pair, status, actions, resources, weather_data, heat_result, risk_label,
                    risk_reasons=risk_reasons, **_resolve_action_routes(
                        token=token, confirm_action=confirm_action, debrief_action=debrief_action,
                    ),
                ), 400
            if (
                len(actions_done) > 20
                or len(actions_done) != len(set(actions_done))
                or any(action_id not in allowed_action_ids for action_id in actions_done)
            ):
                flash('行动清单已更新，请刷新后重新选择。', 'error')
                action_routes = _resolve_action_routes(
                    token=token,
                    confirm_action=confirm_action,
                    debrief_action=debrief_action,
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
                    **action_routes,
                ), 400
            mutation = stage_confirm_action(
                pair,
                status,
                actions_done_count=len(actions_done),
                elder_actions=actions_done,
                source='web',
            )
            # 提交后注销可立即删除数据库行，响应渲染使用本次已写入快照。
            db.session.flush()
            db.session.expunge(pair)
            db.session.expunge(status)
            db.session.commit()
    except OwnerInactiveError:
        flash('照护账号已失效，无法记录确认。', 'error')
        return redirect(url_for('public.action_check'))
    except (OSError, RuntimeError, ValueError):
        db.session.rollback()
        logger.exception('公开确认授权锁不可用，记录未保存')
        flash('确认暂时无法保存，请稍后重试。', 'error')
        return redirect(url_for('public.action_check'))
    _refresh_community_daily_best_effort(
        mutation.community_code,
        mutation.status_date,
        event_logger=logger,
    )
    if request.is_json:
        return jsonify(ok=True, message='已记下你今天做的事。')
    flash('已记下你今天做的事。', 'success')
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
    formal_rejection = _reject_formal_web_action_write()
    if formal_rejection is not None:
        return formal_rejection

    short_code = sanitize_input(request.form.get('short_code'), max_length=12) or ''
    short_code = short_code.replace(' ', '').strip()
    token = sanitize_input(request.form.get('token') or token, max_length=200)
    resolution_token = token or _get_pair_token()
    pair = _resolve_pair_from_session_or_code(
        short_code,
        token=resolution_token,
        mark_token_used=False,
    )
    if not pair:
        flash('短码无效或已失效', 'error')
        return redirect(url_for('public.action_check'))
    try:
        with _active_pair_write_guard(pair) as locked_pair:
            if locked_pair is None:
                flash('这个短码已停用，求助没有记下。请直接给家人打电话。', 'error')
                return redirect(url_for('public.action_check'))
            pair = locked_pair
            if (token or request.path.startswith('/e/')) and not _validate_pair_token_binding(
                pair, short_code, token
            ):
                flash('短码不对或链接已失效，请让家人重新发一个。', 'error')
                return redirect(url_for('public.action_check'))
            if (
                not _pair_short_code_is_valid(pair)
                and not _validate_pair_action_token(pair, short_code, resolution_token)
            ):
                flash('短码不对或链接已失效，请让家人重新发一个。', 'error')
                return redirect(url_for('public.action_check'))
            status_date = today_local()
            (
                status,
                actions,
                resources,
                weather_data,
                heat_result,
                risk_label,
                risk_reasons,
            ) = _build_action_context(pair, status_date)
            mutation = stage_help_action(pair, status, source='web')
            # 提交后注销可立即删除数据库行，响应渲染使用本次已写入快照。
            db.session.flush()
            db.session.expunge(pair)
            db.session.expunge(status)
            db.session.commit()
    except OwnerInactiveError:
        flash('家人的账号已失效，求助没有记下。请直接给家人打电话。', 'error')
        return redirect(url_for('public.action_check'))
    except (OSError, RuntimeError, ValueError):
        db.session.rollback()
        logger.exception('公开求助授权锁不可用，记录未保存')
        flash('还不能确认求助有没有记下，请直接给家人打电话。', 'error')
        return redirect(url_for('public.action_check'))
    _refresh_community_daily_best_effort(
        mutation.community_code,
        mutation.status_date,
        event_logger=logger,
    )
    flash('求助已记下。这里不会自动通知家人，请直接给家人打电话。', 'success')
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


def _handle_action_debrief(token=None, confirm_action=None, debrief_action=None, focus_debrief=False):
    formal_rejection = _reject_formal_web_action_write()
    if formal_rejection is not None:
        return formal_rejection

    short_code = sanitize_input(request.form.get('short_code'), max_length=12) or ''
    short_code = short_code.replace(' ', '').strip()
    token = sanitize_input(request.form.get('token') or token, max_length=200)
    resolution_token = token or _get_pair_token()
    pair = _resolve_pair_from_session_or_code(
        short_code,
        token=resolution_token,
        mark_token_used=False,
    )
    if not pair:
        flash('短码无效或已失效', 'error')
        return redirect(url_for('public.action_check'))

    try:
        with _active_pair_write_guard(pair) as locked_pair:
            if locked_pair is None:
                flash('绑定已停用，事后记录没有保存。', 'error')
                return redirect(url_for('public.action_check'))
            pair = locked_pair
            if (token or request.path.startswith('/e/')) and not _validate_pair_token_binding(
                pair, short_code, token
            ):
                flash('短码不对或链接已失效，请让家人重新发一个。', 'error')
                return redirect(url_for('public.action_check'))
            if (
                not _pair_short_code_is_valid(pair)
                and not _validate_pair_action_token(pair, short_code, resolution_token)
            ):
                flash('短码不对或链接已失效，请让家人重新发一个。', 'error')
                return redirect(url_for('public.action_check'))
            answers = debrief_answers(request.form, request.files)
            if answers is None:
                # 无效表单不能消耗专属链接，也不能覆盖当天展示授权。
                db.session.rollback()
                flash('事后记录没有保存。请重新打开页面，至少选一项再提交。', 'error')
                return redirect(url_for('public.action_check'))
            optin = request.form.get('debrief_optin') == '1'
            status_date = today_local()
            (
                status,
                actions,
                resources,
                weather_data,
                heat_result,
                risk_label,
                risk_reasons,
            ) = _build_action_context(pair, status_date)
            mutation = stage_debrief_action(
                pair,
                status,
                answers={key: answers[key] or '' for key in ('question_1', 'question_2', 'question_3')},
                difficulty=answers['difficulty'] or '',
                opt_in=optin,
                source='web',
            )
            # 提交后注销可立即删除数据库行，响应渲染使用本次已写入快照。
            db.session.flush()
            db.session.expunge(pair)
            db.session.expunge(status)
            db.session.commit()
    except OwnerInactiveError:
        flash('照护账号已失效，事后记录没有保存。', 'error')
        return redirect(url_for('public.action_check'))
    except (OSError, RuntimeError, ValueError):
        db.session.rollback()
        logger.exception('公开复盘授权锁不可用，记录未保存')
        flash('事后记录暂时无法保存，请稍后重试。', 'error')
        return redirect(url_for('public.action_check'))
    _refresh_community_daily_best_effort(
        mutation.community_code,
        mutation.status_date,
        event_logger=logger,
    )
    message = ('回答已保存。这里不会发出求助。需要帮忙，请点“我需要帮忙”，并直接给家人打电话。'
               if answers['question_3'] == '需要' else '事后记录已保存。')
    message += ('已允许这位家人查看今天的回答。' if optin else '这位家人在照护详情里看不到你今天的回答。')
    flash(message, 'success')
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
    # 按现有权限选择入口。体验、公开查询和正式工作台分别标注。
    default_caregiver_next = url_for('user.pair_management')
    caregiver_next = default_caregiver_next
    community_next = url_for('user.community_dashboard')

    if is_guest:
        caregiver_target = url_for('guest_experience.page', view='overview')
        caregiver_action_label = '体验家庭照护'
        caregiver_requires_login = False
    elif is_real_user and role in {'user', 'caregiver', 'admin'}:
        caregiver_target = caregiver_next
        caregiver_action_label = '进入家庭照护'
        caregiver_requires_login = False
    elif is_real_user:
        caregiver_target = url_for('public.role_entry')
        caregiver_action_label = '请使用家庭账号'
        caregiver_requires_login = False
    else:
        caregiver_target = url_for(
            'public.guest_login',
            next=url_for('guest_experience.page', view='overview'),
        )
        caregiver_action_label = '体验家庭照护'
        caregiver_requires_login = False

    if is_real_user:
        if role in ('community', 'admin'):
            community_target = community_next
            community_action_label = '进入社区工作台'
        else:
            community_target = url_for('public.public_risk')
            community_action_label = '看今天的天气风险'
        community_requires_login = False
    elif is_guest:
        community_target = url_for('public.public_risk')
        community_action_label = '看今天的天气风险'
        community_requires_login = False
    else:
        community_target = url_for('public.public_risk')
        community_action_label = '看今天的天气风险'
        community_requires_login = False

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


def render_account_link_page():
    """只呈现跨端账号所需的最小信息，不读取健康档案。"""
    last_link_code = session.pop('last_mini_link_code', None)
    last_link_expires_at = session.pop('last_mini_link_expires_at', None)
    return render_template(
        'account_link.html',
        last_link_code=last_link_code,
        last_link_expires_at=last_link_expires_at,
    )


def handle_account_link_phone():
    """复验当前密码后更新待验证手机号标识。"""
    try:
        phone_normalized = normalize_phone(request.form.get('phone'), required=True)
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('public.account_link'))

    current_password = request.form.get('current_password', '')
    if not current_password:
        flash('请输入当前密码后再保存手机号。', 'error')
        return redirect(url_for('public.account_link'))

    try:
        owner_user_id = int(current_user.id)
        with owner_write_guard(owner_user_id) as locked_user:
            if not locked_user.check_password(current_password):
                flash('当前密码不正确，本次更改未保存。', 'error')
                return redirect(url_for('public.account_link'))
            if locked_user.phone_normalized != phone_normalized:
                locked_user.phone_normalized = phone_normalized
                locked_user.phone_verified_at = None
            db.session.commit()
    except OwnerInactiveError:
        flash('账号已失效，请重新登录。', 'error')
        return redirect(url_for('public.login'))
    except IntegrityError:
        db.session.rollback()
        flash('手机号暂时无法保存，请稍后重试。', 'error')
        return redirect(url_for('public.account_link'))
    except (OSError, RuntimeError, ValueError):
        db.session.rollback()
        logger.exception('跨端账号手机号保存失败')
        flash('手机号暂时无法保存，请稍后重试。', 'error')
        return redirect(url_for('public.account_link'))

    flash('手机号已保存为待验证标识，当前不能用于登录。', 'success')
    return redirect(url_for('public.account_link'))


def handle_account_link_code():
    """复验当前密码后生成一次性八位绑定码。"""
    if request.form.get('miniprogram_privacy_consent') != '1':
        flash('请先阅读并同意跨端绑定说明。', 'error')
        return redirect(url_for('public.account_link'))
    current_password = request.form.get('current_password', '')
    if not current_password:
        flash('请输入当前密码后再生成绑定码。', 'error')
        return redirect(url_for('public.account_link'))

    try:
        owner_user_id = int(current_user.id)
        with owner_write_guard(owner_user_id) as locked_user:
            if not locked_user.check_password(current_password):
                flash('当前密码不正确，未生成绑定码。', 'error')
                return redirect(url_for('public.account_link'))
            challenge = create_account_link_challenge(owner_user_id)
        session['last_mini_link_code'] = challenge['code']
        session['last_mini_link_expires_at'] = challenge['expires_at']
        flash('一次性绑定码已生成，请在 10 分钟内到微信小程序输入。', 'success')
    except OwnerInactiveError:
        flash('账号已失效，请重新登录。', 'error')
        return redirect(url_for('public.login'))
    except AccountLinkError as exc:
        flash(exc.message, 'error')
    except (OSError, RuntimeError, ValueError):
        db.session.rollback()
        logger.exception('小程序一次性绑定码生成失败')
        flash('绑定码暂时无法生成，请稍后重试。', 'error')
    return redirect(url_for('public.account_link'))


def handle_login(next_url):
    safe_next = _safe_next_url(next_url)
    if request.method == 'POST':
        # 输入验证
        username = request.form.get('username', '').strip()
        normalized_username = _normalize_login_identifier(username)
        try:
            normalized_phone = normalize_phone(username)
        except ValueError:
            normalized_phone = None
        password = request.form.get('password', '')
        remember_flag = request.form.get('remember') in ('1', 'on', 'true', 'yes')

        # 基本验证
        if not username or not password:
            flash('请输入用户名或已验证手机号和密码', 'error')
            return render_template('login.html', next=safe_next)

        # 限制长度防止攻击
        if len(username) > 50 or len(password) > 100:
            flash('输入内容过长', 'error')
            return render_template('login.html', next=safe_next)

        if normalized_phone:
            user = User.query.filter(
                User.deleted_at.is_(None),
                User.phone_normalized == normalized_phone,
                User.phone_verified_at.is_not(None),
            ).first()
            if user is None:
                user = _find_user_by_username(username)
            canonical_identifier = (
                normalized_phone
                if user is None
                else _normalize_login_identifier(user.username)
            )
        else:
            user = _find_user_by_username(username)
            canonical_identifier = normalized_username
        login_subject = _login_attempt_subject(user, canonical_identifier)

        # 账户锁定检查（防暴力破解）
        lockout_key = _login_lockout_key(login_subject)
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
                    logger.warning(
                        "账户被锁定(redis): user_id=%s identifier_len=%s remaining=%ds",
                        getattr(user, 'id', None),
                        len(username),
                        remaining,
                    )
                    flash(f'登录失败次数过多，请 {remaining // 60 + 1} 分钟后再试', 'error')
                    return render_template('login.html', next=safe_next)
            except Exception:
                logger.warning("Redis 锁定检查失败，回退数据库兜底", exc_info=True)
                redis_client = None

        if not redis_client:
            try:
                db_locked, db_remaining = _get_login_lock_state_from_db(
                    login_subject,
                    max_failures,
                    lockout_seconds,
                )
                if db_locked:
                    logger.warning(
                        "账户被锁定(db): user_id=%s identifier_len=%s remaining=%ds",
                        getattr(user, 'id', None),
                        len(username),
                        db_remaining,
                    )
                    flash(f'登录失败次数过多，请 {db_remaining // 60 + 1} 分钟后再试', 'error')
                    return render_template('login.html', next=safe_next)
            except Exception:
                logger.warning("数据库锁定检查失败", exc_info=True)

        # 不存在的账号也执行同成本密码校验，缩小账号枚举的时间差。
        password_matches = (
            user.check_password(password)
            if user is not None
            else check_password_hash(_DUMMY_LOGIN_PASSWORD_HASH, password)
        )
        if user and password_matches:
            # 登录成功，清除失败计数
            if redis_client:
                try:
                    redis_client.delete(lockout_key)
                except Exception:
                    logger.warning("Redis 清除失败计数失败，回退数据库兜底", exc_info=True)
                    redis_client = None
            if not redis_client:
                try:
                    _clear_login_failures_db(login_subject)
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
            logger.info("用户登录成功: user_id=%s", user.id)

            if safe_next:
                return redirect(safe_next)

            if (
                current_app.config.get('WECHAT_FORMAL_RUNTIME')
                and not current_app.config.get('WEB_PRIVATE_FEATURES_ENABLED')
                and user.role in {'user', 'caregiver'}
            ):
                return redirect(url_for('public.account_link'))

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
                _record_login_failure_db(
                    login_subject,
                    max_failures,
                    lockout_seconds,
                )
            except Exception:
                logger.warning("数据库递增失败计数失败", exc_info=True)

        logger.warning("登录失败: identifier_len=%s", len(username))
        flash('用户名、已验证手机号或密码错误', 'error')

    return render_template('login.html', next=safe_next)


_REGISTRATION_FORM_FIELD_LIMITS = {
    'username': 25,
    'email': 120,
    'phone': 24,
    'age': 3,
    'gender': 10,
    'community': 100,
}


def _preserve_registration_form_data():
    """只在会话中暂存可回填字段，密码和 CSRF 永不保留。"""
    session['registration_form_data'] = {
        field: str(request.form.get(field) or '')[:max_length]
        for field, max_length in _REGISTRATION_FORM_FIELD_LIMITS.items()
    }


def _registration_validation_error(messages):
    _preserve_registration_form_data()
    if isinstance(messages, str):
        messages = [messages]
    unique_messages = list(dict.fromkeys(messages))
    flash('请检查以下内容：' + '；'.join(unique_messages), 'error')
    return redirect(url_for('public.register'))


def _registration_processed_response():
    # 占用与新建对外保持相同响应，防止匿名访客枚举账号。
    session.pop('registration_form_data', None)
    flash(
        '注册信息已提交，请尝试登录。'
        '若无法登录，请更换用户名后重新注册。',
        'success',
    )
    if (
        current_app.config.get('WECHAT_FORMAL_RUNTIME')
        and not current_app.config.get('WEB_PRIVATE_FEATURES_ENABLED')
    ):
        next_endpoint = 'public.account_link'
    else:
        next_endpoint = 'user.pair_management'
    response = redirect(url_for('public.login', next=url_for(next_endpoint)))
    return response


def handle_register():
    if current_user.is_authenticated and not is_guest_user(current_user):
        return redirect(
            url_for(_role_landing_endpoint(getattr(current_user, 'role', None)))
        )

    if request.method == 'POST':
        validation_errors = []

        # 验证用户名
        valid, result = validate_username(request.form.get('username'))
        if valid:
            username = result
            if is_reserved_internal_username(username):
                validation_errors.append(
                    '该用户名属于系统保留命名空间，请换一个用户名。'
                )
            try:
                username_as_phone = normalize_phone(username)
            except ValueError:
                username_as_phone = None
            if username_as_phone:
                validation_errors.append(
                    '用户名不能使用手机号格式，请换一个用户名。'
                )
        else:
            username = None
            validation_errors.append(result)

        # 验证密码
        valid, result = validate_password(request.form.get('password'))
        if valid:
            password = result
        else:
            password = None
            validation_errors.append(result)
        valid, confirmation_result = validate_password_confirmation(
            request.form.get('password'),
            request.form.get('confirm_password'),
        )
        if not valid:
            validation_errors.append(confirmation_result)

        # 验证邮箱
        valid, result = validate_email(request.form.get('email'))
        if valid:
            email = result
        else:
            email = None
            validation_errors.append(result)

        # 手机号只保存为待验证标识；接入短信校验前不能用于登录。
        try:
            phone_normalized = normalize_phone(request.form.get('phone'))
        except ValueError as exc:
            phone_normalized = None
            validation_errors.append(str(exc))

        # 验证年龄
        valid, result = validate_age(request.form.get('age'))
        if valid:
            age = result
        else:
            age = None
            validation_errors.append(result)

        # 验证性别
        valid, result = validate_gender(request.form.get('gender'))
        if valid:
            gender = result
        else:
            gender = None
            validation_errors.append(result)

        # 社区信息
        community = sanitize_input(request.form.get('community'), max_length=100)

        if validation_errors:
            return _registration_validation_error(validation_errors)

        # 所有语法合法的注册处理在任何身份占用查询前先原子预留配额。
        # 新建、已占用与并发唯一索引竞争统一消耗一次，避免配额成为枚举信号。
        session.pop('registration_form_data', None)
        reserve_registration_processed_quota()

        user = User(
            username=username,
            email=email,
            phone_normalized=phone_normalized,
            age=age,
            gender=gender,
            community=community,
            role='caregiver',
        )
        user.set_password(password)

        username_taken = User.query.filter(
            db.func.lower(User.username) == _normalize_login_identifier(username)
        ).first() is not None
        email_taken = bool(
            email and User.query.filter_by(email=email).first() is not None
        )
        if any(
            (
                username_taken,
                email_taken,
            )
        ):
            return _registration_processed_response()

        try:
            db.session.add(user)
            if request.form.get('health_consent') == 'on':
                from services.account_service import grant_health_consent
                grant_health_consent(user, user)
            db.session.commit()
        except IntegrityError:
            # 用户名与邮箱唯一索引负责处理并发注册竞争。
            db.session.rollback()
            return _registration_processed_response()

        logger.info("新用户注册: user_id=%s", user.id)
        return _registration_processed_response()

    communities = Community.query.all()
    form_data = session.pop('registration_form_data', {})
    return render_template(
        'register.html',
        communities=communities,
        form_data=form_data,
        location_suggestions=_configured_location_suggestions(),
    )


def _verified_cooling_map_point(resource):
    """把仍在人工核验有效期内的 GCJ-02 点位转换为公开地图数据。"""
    if compute_verify_status(resource) != 'verified':
        return None
    if (
        resource.coordinate_verified_at is None
        or resource.coordinate_system != 'GCJ-02'
        or not str(resource.coordinate_source or '').strip()
        or resource.latitude is None
        or resource.longitude is None
    ):
        return None

    try:
        latitude = float(resource.latitude)
        longitude = float(resource.longitude)
        verified_at = ensure_utc_aware(resource.coordinate_verified_at)
    except (TypeError, ValueError):
        return None
    if (
        not math.isfinite(latitude)
        or not math.isfinite(longitude)
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        return None

    now = utcnow()
    verification_ttl_days = current_app.config.get(
        'COOLING_COORDINATE_VERIFICATION_TTL_DAYS',
        365,
    )
    try:
        verification_ttl_days = max(30, min(int(verification_ttl_days), 730))
    except (TypeError, ValueError):
        verification_ttl_days = 365
    if (
        verified_at > now + timedelta(minutes=5)
        or now - verified_at > timedelta(days=verification_ttl_days)
    ):
        return None

    center_latitude = math.radians(COOLING_MAP_CENTER_LATITUDE)
    point_latitude = math.radians(latitude)
    latitude_delta = point_latitude - center_latitude
    longitude_delta = math.radians(
        longitude - COOLING_MAP_CENTER_LONGITUDE
    )
    haversine = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(center_latitude)
        * math.cos(point_latitude)
        * math.sin(longitude_delta / 2) ** 2
    )
    distance_km = 6371.0088 * 2 * math.atan2(
        math.sqrt(haversine),
        math.sqrt(max(0.0, 1 - haversine)),
    )
    if distance_km > COOLING_MAP_MAX_DISTANCE_KM:
        return None

    return {
        'id': resource.id,
        'name': resource.name,
        'community': resource.community_code,
        'type': resource.resource_type,
        'address': resource.address_hint,
        'open_hours': resource.open_hours,
        'has_ac': bool(resource.has_ac),
        'is_accessible': bool(resource.is_accessible),
        'lat': latitude,
        'lng': longitude,
        'coordinate_system': 'GCJ-02',
    }


def render_cooling_resources_page(
    community,
    resource_type,
    has_ac_raw,
    is_accessible_raw,
    open_only,
    cooling_candidates=None,
):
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
    cooling_weather_source = None
    if (isinstance(cooling_weather, dict)
            and not isinstance(cooling_weather.get('temperature'), bool)
            and is_live_observational_weather(cooling_weather)):
        outdoor_temp = float(cooling_weather['temperature'])
        cooling_weather_source = weather_source_label(cooling_weather)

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
    cooling_filters_enabled = bool(all_resources)
    candidate_preview = list(cooling_candidates or [])
    communities = sorted({item.community_code for item in all_resources if item.community_code})
    resource_types = sorted({item.resource_type for item in all_resources if item.resource_type})
    resource_cards = present_cooling_cards(resources)
    verified_cards = [card for card in resource_cards if card.verify_status == 'verified']
    pending_cards = [card for card in resource_cards if card.verify_status != 'verified']
    grouped = {}
    map_points = []
    for card in verified_cards:
        item = card.resource
        grouped.setdefault(item.community_code or '未标注社区', []).append(card)
        map_point = _verified_cooling_map_point(item)
        if map_point is not None:
            map_points.append(map_point)

    amap_key = current_app.config.get('AMAP_JS_API_KEY')
    amap_security_js_code = current_app.config.get('AMAP_SECURITY_JS_CODE')
    feedback_actor = resolve_feedback_actor(current_user, session) if verified_cards else None
    feedback_contexts = {}
    if feedback_actor and feedback_actor.ok:
        csrf_token = generate_csrf_token()
        feedback_contexts = {
            card.id: feedback_context(feedback_actor, card.resource, csrf_token)
            for card in verified_cards
        }
    response = make_response(render_template(
        'cooling.html',
        feedback_contexts=feedback_contexts,
        feedback_labels=FEEDBACK_LABELS,
        feedback_needs_choice=feedback_actor and feedback_actor.ambiguous,
        resources_by_community=grouped,
        verified_cards=verified_cards,
        pending_cards=pending_cards,
        total=len(verified_cards),
        communities=communities,
        resource_types=resource_types,
        selected_community=community or '',
        selected_resource_type=resource_type or '',
        selected_has_ac=has_ac_raw if has_ac_raw is not None else '',
        selected_is_accessible=is_accessible_raw if is_accessible_raw is not None else '',
        open_only=open_only_flag,
        map_points=map_points,
        map_point_ids={point['id'] for point in map_points},
        amap_key=amap_key,
        amap_security_js_code=amap_security_js_code,
        cooling_weather=cooling_weather,
        cooling_weather_location=weather_location,
        cooling_weather_source=cooling_weather_source,
        outdoor_temp=outdoor_temp,
        cooling_candidates=candidate_preview,
        cooling_filters_enabled=cooling_filters_enabled,
    ))
    # 表单和回执只属于本次会话，避免中间缓存复用。
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Cloudflare-CDN-Cache-Control'] = 'no-store'
    if not map_points or not amap_key:
        # 没有可计算距离的正式点位时，浏览器不应提供定位能力。
        response.headers['Permissions-Policy'] = (
            'camera=(), microphone=(), geolocation=(), payment=(), usb=()'
        )
    return response


def render_public_risk_page(location, elder_mode=False):
    """公开风险页与小程序 bootstrap 读取同一持久化快照。"""
    snapshot = get_bootstrap_payload()
    snapshot_location = snapshot.get('location') or {}
    fallback_location = (
        normalize_location_name(location)
        if location
        else normalize_location_name(None)
    )
    location_name = str(snapshot_location.get('name') or fallback_location)
    risk = snapshot.get('risk') if isinstance(snapshot.get('risk'), dict) else {}
    calculation = risk.get('calculation') if isinstance(risk.get('calculation'), dict) else {}
    stored_heat_result = calculation.get('heat_result')
    stored_risk_reasons = calculation.get('risk_reasons')
    risk_ready = (
        snapshot.get('available') is True
        and snapshot.get('stale') is False
        and risk.get('available') is True
        and risk.get('score') is not None
        and risk.get('level') in HEAT_RISK_LABELS.values()
        and isinstance(stored_heat_result, dict)
        and isinstance(stored_risk_reasons, list)
    )
    weather_data = snapshot.get('current') if risk_ready else None
    heat_result = dict(stored_heat_result) if risk_ready else None
    risk_reasons = list(stored_risk_reasons) if risk_ready else []
    risk_label = risk.get('level') if risk_ready else None
    return render_template(
        'risk.html',
        location=location_name,
        weather=weather_data,
        heat_result=heat_result,
        risk_label=risk_label,
        risk=risk,
        actions=(snapshot.get('actions') or []) if risk_ready else [],
        risk_reasons=risk_reasons,
        family_reminder=snapshot.get('family_reminder'),
        official_alerts=public_official_alerts(location_name),
        page_checked_ms=int(utcnow().timestamp() * 1000),
        expires_at=snapshot.get('expires_at') if risk_ready else None,
        expires_label=beijing_weather_time(snapshot.get('expires_at')) if risk_ready else '',
        elder_mode=elder_mode,
        miniprogram_qr=configured_miniprogram_qr(),
    )


def handle_guest_login(next_url=None):
    if current_user.is_authenticated and not is_guest_user(current_user):
        return redirect(
            url_for(_role_landing_endpoint(getattr(current_user, 'role', None)))
        )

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
    if request.method in ('GET', 'HEAD'):
        return render_template('logout_confirm.html')

    if not is_guest_user(current_user):
        owner_user_id = int(current_user.id)
        try:
            with owner_write_guard(owner_user_id) as locked_user:
                # 一次主动退出撤销同账号所有旧 Web/remember 身份。
                previous_auth_version = int(locked_user.auth_version)
                next_auth_version = previous_auth_version + 1
                locked_user.auth_version = next_auth_version
                # 网页退出不应误踢仍有效的小程序会话；仅迁移当前有效绑定，
                # 已因改密失效的旧绑定继续保持失效，不能被退出操作重新激活。
                MiniProgramIdentity.query.filter(
                    MiniProgramIdentity.user_id == owner_user_id,
                    MiniProgramIdentity.binding_auth_version
                    == previous_auth_version,
                ).update(
                    {
                        MiniProgramIdentity.binding_auth_version:
                        next_auth_version,
                    },
                    synchronize_session=False,
                )
                db.session.commit()
        except OwnerInactiveError:
            # 账号已在并发请求中注销，旧身份已由墓碑失效，继续清理本地会话。
            db.session.rollback()
        except (OSError, RuntimeError, SQLAlchemyError, ValueError):
            db.session.rollback()
            logger.exception('退出时撤销账号会话失败: user_id=%s', owner_user_id)
            flash('退出暂时未完成，请稍后重试。', 'error')
            return render_template('logout_confirm.html'), 503

    _clear_identity_scoped_session()
    logout_user()
    return redirect(url_for('public.index'))
