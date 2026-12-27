"""公开入口、账号认证与游客身份切换。"""
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlparse

from flask import current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_user, logout_user
from sqlalchemy import or_

from core.constants import (
    GUEST_ID_PREFIX, PAIR_SESSION_ID_KEY, PAIR_SESSION_CODE_KEY, PAIR_TOKEN_SESSION_KEY,
)
from core import redis_cache
from core.extensions import db
from core.security import hash_identifier
from core.time_utils import utcnow, ensure_utc_aware
from core.weather import get_weather_with_cache, normalize_location_name
from core.weather_values import is_live_observation, weather_source_label
from core.guest import GuestUser, guest_experience_error_response, is_guest_user
from services.guest_experience import GuestExperienceError, delete_experience, get_experience
from core.db_models import Community, CoolingResource, ShortCodeAttempt, User
from services.care_guidance import (
    action_plan,
    assess_heat_weather,
    heat_weather_available,
    personal_heat_levels,
)
from services.heat_action_service import HeatActionService
from utils.parsers import parse_bool, parse_finite_number
from utils.validators import (
    validate_username,
    validate_password,
    validate_email,
    validate_age,
    validate_gender,
    sanitize_input,
)


logger = logging.getLogger(__name__)


IDENTITY_SCOPED_SESSION_KEYS = frozenset({
    PAIR_SESSION_ID_KEY,
    PAIR_SESSION_CODE_KEY,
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


def render_role_entry():
    is_authenticated = current_user.is_authenticated
    is_guest = is_authenticated and is_guest_user(current_user)
    is_real_user = is_authenticated and not is_guest
    role = getattr(current_user, 'role', None) if is_authenticated else None
    # 按现有权限选择入口。体验、公开查询和正式工作台分别标注。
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
        caregiver_action_label = '进入家庭照护'
        caregiver_requires_login = False
    else:
        caregiver_target = url_for('public.guest_login', next=url_for('guest_experience.page', view='overview'))
        caregiver_action_label = '体验家庭照护'
        caregiver_requires_login = False

    if is_real_user:
        if role in ('community', 'admin'):
            community_target = community_next
            community_action_label = '进入社区工作台'
        else:
            community_target = url_for('public.cooling_resources')
            community_action_label = '查看避暑地点'
        community_requires_login = False
    elif is_guest:
        community_target = url_for('public.cooling_resources')
        community_action_label = '查看避暑地点'
        community_requires_login = False
    else:
        community_target = url_for('public.login', next=community_next)
        community_action_label = '社区人员登录'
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
            redis_client = redis_cache.get_client()
        except Exception as exc:
            logger.warning("Redis 客户端初始化失败，登录锁定将回退数据库兜底: %s", type(exc).__name__)

        if redis_client:
            try:
                fail_count = int(redis_client.get(lockout_key) or 0)
                if fail_count >= max_failures:
                    ttl = redis_client.ttl(lockout_key)
                    remaining = max(ttl, 0)
                    logger.warning("账户被锁定(redis)")
                    flash(f'登录失败次数过多，请 {remaining // 60 + 1} 分钟后再试', 'error')
                    return render_template('login.html', next=next_url)
            except Exception as exc:
                logger.warning("Redis 锁定检查失败，回退数据库兜底: %s", type(exc).__name__)
                redis_client = None

        if not redis_client:
            try:
                db_locked, db_remaining = _get_login_lock_state_from_db(normalized_username, max_failures, lockout_seconds)
                if db_locked:
                    logger.warning("账户被锁定(db)")
                    flash(f'登录失败次数过多，请 {db_remaining // 60 + 1} 分钟后再试', 'error')
                    return render_template('login.html', next=next_url)
            except Exception as exc:
                logger.warning("数据库锁定检查失败: %s", type(exc).__name__)

        if user and user.check_password(password):
            # 登录成功，清除失败计数
            if redis_client:
                try:
                    redis_client.delete(lockout_key)
                except Exception as exc:
                    logger.warning("Redis 清除失败计数失败，回退数据库兜底: %s", type(exc).__name__)
                    redis_client = None
            if not redis_client:
                try:
                    _clear_login_failures_db(normalized_username)
                except Exception as exc:
                    logger.warning("数据库清除失败计数失败: %s", type(exc).__name__)
            _clear_identity_scoped_session()
            login_user(
                user,
                remember=remember_flag,
                duration=timedelta(days=30) if remember_flag else None,
            )
            user.last_login = utcnow()
            db.session.commit()
            logger.info("用户登录成功")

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
            except Exception as exc:
                logger.warning("Redis 递增失败计数失败，回退数据库兜底: %s", type(exc).__name__)
                redis_client = None
        if not redis_client:
            try:
                _record_login_failure_db(normalized_username, max_failures, lockout_seconds)
            except Exception as exc:
                logger.warning("数据库递增失败计数失败: %s", type(exc).__name__)

        logger.warning("登录失败")
        flash('用户名或密码错误', 'error')

    return render_template('login.html', next=next_url)


def handle_register():
    if request.method == 'POST':
        # 在任何字段正则、HTML 解析或清理前拒绝超长原始社区值。
        raw_community = request.form.get('community')
        if raw_community and len(raw_community) > 100:
            flash('社区名称不能超过100字符', 'error')
            return redirect(url_for('public.register'))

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

        community = sanitize_input(raw_community, max_length=100)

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
        logger.info("新用户注册")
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
        logger.warning("避暑资源页天气读取失败，已隐藏室外温度计: %s", type(exc).__name__)
        cooling_weather = {}
    outdoor_temp = None
    if is_live_observation(cooling_weather):
        outdoor_temp = parse_finite_number(cooling_weather.get('temperature'))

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
        cooling_weather_source=weather_source_label(cooling_weather),
        outdoor_temp=outdoor_temp
    )


def render_public_risk_page(location):
    location = normalize_location_name(location) if location else normalize_location_name(None)
    weather_data, _ = get_weather_with_cache(location)
    if not heat_weather_available(weather_data):
        return render_template(
            'risk.html',
            location=location,
            weather=None,
            heat_result=None,
            risk_label=None,
            actions=[],
            risk_reasons=[]
        )

    heat_result, risk_label = assess_heat_weather(location, weather_data)
    actions = action_plan(risk_label)
    risk_reasons = HeatActionService().build_risk_reasons(heat_result)
    return render_template(
        'risk.html',
        location=location,
        weather=weather_data,
        heat_result=heat_result,
        adjusted_levels=personal_heat_levels(heat_result),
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
