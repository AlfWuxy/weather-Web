"""公开短码与行动链接的查找、确认、求助及复盘。"""
from datetime import timedelta

from flask import current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user

from core.constants import PAIR_SESSION_ID_KEY, PAIR_SESSION_CODE_KEY, PAIR_TOKEN_SESSION_KEY
from core.extensions import db
from core.security import (
    hash_identifier,
    hash_pair_token,
    hash_short_code,
    rate_limit_key,
    verify_pair_token,
)
from core.time_utils import today_local, utcnow, ensure_utc_aware
from core.usage import log_usage_event
from core.weather import get_weather_with_cache, normalize_location_name
from core.db_models import (
    CoolingResource,
    DailyStatus,
    Debrief,
    Pair,
    PairActionToken,
    PairLink,
    ShortCodeAttempt,
)
from services.pairing import create_pair_record
from services.care_activity import recent_pair_series, refresh_community_daily
from services.care_guidance import (
    action_plan,
    assess_heat_weather,
    heat_weather_available,
    personal_heat_levels,
    valid_action_selection,
)
from services.heat_action_service import HeatActionService
from utils.audit_log import log_security_event
from utils.database import atomic_transaction
from utils.validators import sanitize_input


DEBRIEF_QUESTIONS = (
    ('question_1', '今天行动完成度', ('完成', '部分完成', '未完成')),
    ('question_2', '主要支持来源', ('家人', '邻里', '社区服务', '无')),
    ('question_3', '是否需要更多支持', ('需要', '不需要', '不确定')),
)


def _short_code_guard_config():
    max_failures = current_app.config.get('SHORT_CODE_FAIL_MAX', 5)
    window_minutes = current_app.config.get('SHORT_CODE_FAIL_WINDOW_MINUTES', 30)
    lock_minutes = current_app.config.get('SHORT_CODE_LOCK_MINUTES', 30)
    return max_failures, window_minutes, lock_minutes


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
    try:
        with atomic_transaction():
            # 消费短码与创建受限绑定必须同事务；并发兑换不能重复消费。
            claimed = PairLink.query.filter_by(id=link.id, status='active', redeemed_at=None).update(
                {'status': 'redeeming'}, synchronize_session=False)
            if claimed != 1:
                raise ResourceLimitError('短码已被使用，请重新获取')
            if not pair:
                pair = create_pair_record(link.caregiver_id, link.community_code)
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


def _build_action_context(pair, status_date):
    location = normalize_location_name(pair.location_query or pair.community_code)
    weather_data, _ = get_weather_with_cache(location)
    resources = CoolingResource.query.filter_by(
        community_code=pair.community_code,
        is_active=True
    ).all()
    if not heat_weather_available(weather_data):
        status = _get_or_create_daily_status(pair, status_date, None)
        return status, [], resources, None, None, None, []

    heat_result, risk_label = assess_heat_weather(location, weather_data)
    risk_reasons = HeatActionService().build_risk_reasons(heat_result)
    status = _get_or_create_daily_status(pair, status_date, risk_label)
    actions = action_plan(risk_label)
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
    recent_series = recent_pair_series(pair.id) if pair else []
    return render_template(
        'action_checkin.html',
        stage='respond',
        pair=pair,
        status=status,
        actions=actions,
        resources=resources,
        weather=weather_data,
        heat_result=heat_result,
        adjusted_levels=personal_heat_levels(heat_result),
        risk_label=risk_label,
        risk_reasons=risk_reasons,
        recent_series=recent_series,
        token=token,
        confirm_action=confirm_action,
        help_action=help_action,
        debrief_action=debrief_action,
        debrief_questions=DEBRIEF_QUESTIONS,
        focus_debrief=focus_debrief
    )


def _action_routes(token):
    if not token:
        return {}
    return {
        'confirm_action': url_for('public.elder_token_checkin', token=token),
        'help_action': url_for('public.elder_token_help', token=token),
        'debrief_action': url_for('public.elder_token_debrief', token=token),
    }


def handle_action_lookup(token=None, entry_action=None):
    if token:
        session[PAIR_TOKEN_SESSION_KEY] = token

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
            token = session.get(PAIR_TOKEN_SESSION_KEY)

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

        session[PAIR_SESSION_ID_KEY] = pair.id
        session[PAIR_SESSION_CODE_KEY] = pair.short_code
        pair.last_active_at = utcnow()
        _clear_short_code_failures()
        session.pop(PAIR_TOKEN_SESSION_KEY, None)

        status_date = today_local()
        status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
            pair, status_date
        )
        db.session.commit()
        return _render_action_page(
            pair,
            status,
            actions,
            resources,
            weather_data,
            heat_result,
            risk_label,
            risk_reasons=risk_reasons,
            **_action_routes(token)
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
        token = route_token or session.get(PAIR_TOKEN_SESSION_KEY)
    session_pair_id = session.get(PAIR_SESSION_ID_KEY)
    session_pair_code = session.get(PAIR_SESSION_CODE_KEY)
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


def _submitted_pair(token):
    short_code = sanitize_input(request.form.get('short_code'), max_length=12) or ''
    short_code = short_code.replace(' ', '').strip()
    token = sanitize_input(request.form.get('token') or token, max_length=200)
    pair = _resolve_pair_from_session_or_code(short_code, token=token)
    if not pair:
        flash('短码无效或已失效', 'error')
        return None, token, redirect(url_for('public.action_check'))

    if (token or request.path.startswith('/e/')) and not _validate_pair_token_binding(pair, short_code, token):
        flash('短码或令牌无效，请联系照护人确认。', 'error')
        return None, token, redirect(url_for('public.action_check'))
    return pair, token, None


def handle_action_confirm(token=None):
    # 绑定核验可能暂记令牌首次使用时间，勾选无效时不应写入。
    with db.session.no_autoflush:
        pair, token, failure = _submitted_pair(token)
    if failure is not None:
        return failure
    actions_done = request.form.getlist('actions_done')
    if 'actions_done' in request.files or not valid_action_selection(actions_done):
        db.session.rollback()
        flash('行动选项无效，请重新输入短码或打开原行动链接。', 'error')
        return redirect(url_for('public.action_check'))
    action_count = len(actions_done)
    status_date = today_local()
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, status_date
    )
    status.actions_done_count = action_count
    status.confirmed_at = utcnow()
    pair.last_active_at = utcnow()
    db.session.commit()
    log_usage_event(
        'checkin_confirmed',
        user_id=pair.caregiver_id,
        pair_id=pair.id,
        member_id=getattr(pair, 'member_id', None),
        source='web',
        meta={'actions_done_count': action_count},
    )
    refresh_community_daily(pair.community_code, status_date)
    flash('已记录今日确认。', 'success')
    return _render_action_page(
        pair,
        status,
        actions,
        resources,
        weather_data,
        heat_result,
        risk_label,
        risk_reasons=risk_reasons,
        **_action_routes(token)
    )


def handle_action_help(token=None):
    pair, token, failure = _submitted_pair(token)
    if failure is not None:
        return failure
    status_date = today_local()
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, status_date
    )
    status.help_flag = True
    if not status.relay_stage or status.relay_stage == 'none':
        status.relay_stage = 'caregiver'
    pair.last_active_at = utcnow()
    db.session.commit()
    log_usage_event(
        'help_flagged',
        user_id=pair.caregiver_id,
        pair_id=pair.id,
        member_id=getattr(pair, 'member_id', None),
        source='web',
        meta={'relay_stage': status.relay_stage},
    )
    refresh_community_daily(pair.community_code, status_date)
    flash('已记录求助，照护人将收到提醒。', 'success')
    return _render_action_page(
        pair,
        status,
        actions,
        resources,
        weather_data,
        heat_result,
        risk_label,
        risk_reasons=risk_reasons,
        **_action_routes(token)
    )


def _debrief_answers():
    answers = {}
    for name, _, options in DEBRIEF_QUESTIONS:
        values = request.form.getlist(name)
        if len(values) > 1 or name in request.files:
            return None
        value = values[0] if values else ''
        if value and value not in options:
            return None
        answers[name] = value or None
    return answers


def handle_action_debrief(token=None, focus_debrief=False):
    # 绑定核验可能暂记首次令牌使用时间；合法答案与其同一事务提交。
    with db.session.no_autoflush:
        pair, token, failure = _submitted_pair(token)
    if failure is not None:
        return failure
    answers = _debrief_answers()
    if answers is None:
        db.session.rollback()
        flash('复盘选项无效，请重新输入短码或打开原行动链接。', 'error')
        return redirect(url_for('public.action_check'))
    status_date = today_local()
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

    for name, value in answers.items():
        setattr(debrief, name, value)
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
    refresh_community_daily(pair.community_code, status_date)
    flash('复盘已提交，感谢反馈。', 'success')

    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, status_date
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
        focus_debrief=focus_debrief,
        **_action_routes(token)
    )


def render_token_debrief(token):
    short_code = sanitize_input(request.args.get('short_code'), max_length=12)
    pair = _resolve_pair_from_session_or_code(short_code)
    if not pair or not _validate_pair_token_binding(pair, short_code, token):
        return redirect(url_for('public.elder_token_entry', token=token))

    status_date = today_local()
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, status_date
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
        focus_debrief=True,
        **_action_routes(token)
    )
