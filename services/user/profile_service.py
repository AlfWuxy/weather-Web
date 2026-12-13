# -*- coding: utf-8 -*-
"""Profile and assessment routes."""
import json
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import unquote, urlsplit

from flask import current_app, flash, make_response, redirect, render_template, request, session, url_for
from flask_login import current_user, logout_user
from sqlalchemy.exc import IntegrityError

from core import weather as weather_provider
from core.constants import MED_CLIMATE_REVIEW_LABELS, MED_STORAGE_ENV_LABELS, MED_SUPPLY_BUFFER_LABELS
from core.db_models import Community, HealthRiskAssessment, User
from core.extensions import db
from core.guest import build_guest_profile, is_guest_user
from core.heat_inputs import observed_temperature
from core.health_profiles import medication_form_error
from core.notifications import create_notification
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import create_api_token
from core.weather import (
    get_weather_with_cache,
    is_live_observational_weather,
    resolve_weather_city_label,
    normalize_location_name,
)
from services.emergency_triage import screening_safety_gate
from services.user._common import CARE_ROLES
from utils.parsers import json_or_none, safe_json_loads
from utils.validators import (
    sanitize_input,
    validate_age,
    validate_email,
    validate_gender,
    validate_password,
    validate_username,
)

logger = logging.getLogger(__name__)


def _safe_referrer_or_dashboard():
    referrer = request.referrer or ''
    fallback = url_for('user.user_dashboard')
    if (
        not referrer
        or referrer.startswith('//')
        or any(char in referrer for char in ('\r', '\n', '\\'))
    ):
        return fallback

    parsed = urlsplit(referrer)
    if parsed.scheme or parsed.netloc:
        if (
            parsed.scheme not in ('http', 'https')
            or parsed.netloc.lower() != request.host.lower()
        ):
            return fallback

    # 绝对与相对 Referer 最终都收敛成单斜杠开头的本地 path + query。
    local_target = parsed.path or fallback
    if parsed.query:
        local_target = f'{local_target}?{parsed.query}'
    decoded_target = unquote(local_target)
    for candidate in (local_target, decoded_target):
        if (
            any(char in candidate for char in ('\r', '\n', '\\'))
            or not candidate.startswith('/')
            or candidate.startswith('//')
        ):
            return fallback
    local_parts = urlsplit(local_target)
    if local_parts.scheme or local_parts.netloc:
        return fallback
    return local_target


# 这三项只供本人核对准备事项。家人用药类别由家庭成员详情单独读取。
_PREPARATION_FIELDS = (
    ('med_supply_buffer_code', '余药还能用多久', MED_SUPPLY_BUFFER_LABELS),
    ('med_storage_env_code', '药品存放在哪里', MED_STORAGE_ENV_LABELS),
    ('med_climate_review_code', '是否和医生或药师核对过药单', MED_CLIMATE_REVIEW_LABELS),
)
_SHANGHAI = ZoneInfo('Asia/Shanghai')


def _local_stamp(dt):
    if not dt:
        return None
    return ensure_utc_aware(dt).astimezone(_SHANGHAI).strftime('%Y-%m-%d %H:%M')


def _assessment_page(**context):
    """所有页面共用同一份求助提示。浏览器和代理都不缓存个人资料。"""
    response = make_response(render_template(
        'health_assessment.html',
        help_options={
            level: screening_safety_gate({'symptom_level': level})
            for level in ('moderate', 'severe')
        },
        prep_fields=_PREPARATION_FIELDS,
        guest=is_guest_user(current_user),
        may_view_family=getattr(current_user, 'role', None) in CARE_ROLES and not is_guest_user(current_user),
        **context,
    ))
    response.cache_control.no_store = True
    return response


def _personal_record(result, weather_location):
    """仅保存由服务端生成的有限摘要，不写上游原始响应或各项备药选择。"""
    weather = result['weather']
    academic = {key: result[key] for key in (
        'model_version', 'score_role', 'score_label', 'score_disclaimer', 'input_limitations',
        'probability_status', 'cap_semantics', 'cap_gate', 'model_paths', 'fusion_breakdown',
        'component_scores', 'community_context', 'screening', 'weather', 'methodology',
        'chronic_reference_status',
    )}
    academic['location_label'] = resolve_weather_city_label(weather_location)
    academic['observed_local'] = _local_stamp(datetime.fromisoformat(weather['observed_at']))
    hourly = result['layer2_exposure_modulation']
    academic['hourly_status'] = hourly['hourly_status']
    academic['hourly_update_time_kind'] = hourly['hourly_update_time_kind']
    academic['hourly_update_local'] = (
        _local_stamp(datetime.fromisoformat(hourly['hourly_update_time'])) if hourly['hourly_update_time'] else None
    )
    academic['subject'] = 'self'
    payload = {
        'explain': result['explain'], 'rule_version': result['rule_version'],
        'triggered_rules': result['triggered_rules'], 'academic_profile': academic,
    }
    # 旧字段限 100 字符，完整的核实天气数据保留在解释中。
    summary = {key: weather[key] for key in ('data_source', 'temperature', 'humidity')}
    return HealthRiskAssessment(
        user_id=current_user.id, assessment_date=utcnow(),
        weather_condition=json.dumps(summary, ensure_ascii=False),
        risk_score=result['risk_score'], risk_level=result['risk_level'],
        disease_risks=json.dumps(result['disease_risks'], ensure_ascii=False),
        recommendations=json.dumps(result['recommendations'], ensure_ascii=False),
        explain=json_or_none(payload),
    )


def _view_last_assessment(service):
    """仅本次提交后的第一次跳转可展示当次建议，刷新时按记录查看。"""
    recent_id = session.pop('_recent_self_assessment', None)
    if is_guest_user(current_user):
        return _assessment_page()
    record = HealthRiskAssessment.query.filter_by(user_id=current_user.id).order_by(
        HealthRiskAssessment.assessment_date.desc(), HealthRiskAssessment.id.desc()
    ).first()
    if not record:
        return _assessment_page()
    payload = safe_json_loads(record.explain, {})
    academic = payload.get('academic_profile') if isinstance(payload, dict) else None
    version_ok = (
        isinstance(academic, dict) and academic.get('subject') == 'self'
        and academic.get('model_version') == service.model_version
        and academic.get('score_role') == 'exploratory_action_priority'
    )
    date = ensure_utc_aware(record.assessment_date)
    stamp = _local_stamp(date)
    now = utcnow()
    if (version_ok and record.id == recent_id and date
            and timedelta() <= now - date <= timedelta(minutes=5)
            and date.astimezone(_SHANGHAI).date() == now.astimezone(_SHANGHAI).date()):
        return _assessment_page(
            submitted=record, academic=academic, stamp=stamp,
            recommendations=safe_json_loads(record.recommendations, []),
        )
    return _assessment_page(history=True, stamp=stamp, legacy=not version_ok)


def _notify_personal_priority():
    """沿用站内提醒，不根据跨版本的历史分数推断连续患病风险。"""
    if current_app.config.get('FEATURE_NOTIFICATIONS'):
        create_notification(
            current_user.id, title='今天的出行安排值得核对',
            message='本次天气行动优先级较高。请分别查看去程和回程的天气，确认是否需要家人协助。',
            level='warning', category='risk', action_url=url_for('user.health_assessment'),
        )


def health_assessment():
    """本人评估。先处理不适，再逐项核实输入，最后生成可回看的记录。"""
    session.pop('guest_assessment', None)
    if request.method == 'POST':
        session.pop('_recent_self_assessment', None)
        gate = screening_safety_gate(request.form)
        if gate:
            return _assessment_page(gate=gate)

    from services.health_risk_service import HealthRiskService

    service = HealthRiskService()
    if request.method == 'GET' or request.method == 'HEAD':
        return _view_last_assessment(service)

    answers = service.validate_screening(request.form)
    if not answers:
        return _assessment_page(form_error='请完整选择全部 5 项健康筛查后再提交。')
    allowed = set(answers) | {key for key, _, _ in _PREPARATION_FIELDS} | {'csrf_token'}
    if set(request.form) - allowed:
        return _assessment_page(form_error='这里只能提交本人本次选择。请重新填写。')
    error = medication_form_error(request.form)
    if error:
        return _assessment_page(form_error=error, selections=answers)

    guest = is_guest_user(current_user)
    prep = {key: request.form.get(key) or None for key, _, _ in _PREPARATION_FIELDS}
    profile = {
        'user_id': None if guest else current_user.id,
        'age': None if guest else current_user.age,
        'gender': current_user.gender, 'community': current_user.community,
        'has_chronic_disease': current_user.has_chronic_disease,
        'chronic_diseases': current_user.chronic_diseases,
        **prep,
    }
    location = profile['community']
    weather = None
    if not guest and profile['age'] is not None and location:
        try:
            # 不在提交评估时改写本人档案，也不把未知地点换成默认城市。
            if normalize_location_name(location) == location:
                weather, _ = get_weather_with_cache(location)
        except Exception:
            logger.warning('个人评估天气读取失败，保留独立准备清单')
    selections = {**answers, **prep}
    if observed_temperature(weather) is None or not is_live_observational_weather(weather):
        result = service.preparation_without_weather(profile, answers)
    else:
        # 逐时资料可缺省。失效或超时不能丢弃已核实的实况，也不能改写实况字段。
        try:
            hourly = weather_provider.with_care_hours(dict(weather))
            if isinstance(hourly, dict) and 'hourly_series' in hourly:
                weather = {**weather, 'hourly_series': hourly['hourly_series']}
        except Exception:
            logger.warning('个人评估逐时资料暂不可用，仅核对已有字段')
        try:
            result = service.assess_personal_weather_health_risk(profile, weather, screening=answers)
        except Exception:
            db.session.rollback()
            logger.warning('个人评估未完成，保留独立准备清单')
            result = service.preparation_without_weather(profile, answers)
            result['score_disclaimer'] = '本次未能完成计算。请稍后再试。'

    if result.get('status') != 'ok' or guest:
        return _assessment_page(
            hold=result, recommendations=result['recommendations'], selections=selections,
            missing_location=not location,
        )

    try:
        record = _personal_record(result, location)
        db.session.add(record)
        db.session.commit()
        session['_recent_self_assessment'] = record.id
    except Exception:
        db.session.rollback()
        logger.warning('个人评估未能保存')
        return _assessment_page(
            form_error='本次记录未能保存，请稍后再试。', selections=selections,
            recommendations=result['recommendations'],
        )

    if record.risk_level == '高风险':
        _notify_personal_priority()
    return redirect(url_for('user.health_assessment', _anchor='assessment-result'), code=303)


def profile():
    """个人设置"""
    if is_guest_user(current_user):
        flash('游客模式无法修改个人信息，请注册/登录正式账号', 'error')
        return redirect(url_for('user.user_dashboard'))
    if request.method == 'POST':
        form_id = sanitize_input(request.form.get('form_id'), max_length=30) or 'basic'

        if form_id == 'api_token':
            token_name = sanitize_input(request.form.get('token_name'), max_length=80)
            try:
                plain = create_api_token(current_user.id, name=token_name)
                session['last_api_token_plain'] = plain
                flash('API Token 已生成（仅展示一次，请立即复制保存）', 'success')
            except Exception:
                logger.exception("API token create failed")
                flash('生成失败，请稍后重试。', 'error')
            return redirect(url_for('user.profile'))

        if form_id == 'password':
            old_password = request.form.get('old_password', '')
            new_password = request.form.get('new_password', '')
            confirm_password = request.form.get('confirm_password', '')
            if not old_password:
                flash('请输入当前密码', 'error')
                return redirect(url_for('user.profile'))
            if not current_user.check_password(old_password):
                flash('当前密码不正确', 'error')
                return redirect(url_for('user.profile'))
            valid, result = validate_password(new_password)
            if not valid:
                flash(result, 'error')
                return redirect(url_for('user.profile'))
            if new_password != confirm_password:
                flash('两次输入的新密码不一致', 'error')
                return redirect(url_for('user.profile'))
            current_user.set_password(result)
            db.session.commit()
            # get_id 含密码摘要，改密后显式退出，给用户清晰的重新认证路径。
            for key in (
                'guest_id',
                'guest_profile',
                'guest_assessment',
                'pair_token',
                'pair_session_id',
                'pair_session_code',
            ):
                session.pop(key, None)
            logout_user()
            flash('密码已更新，请使用新密码重新登录', 'success')
            return redirect(url_for('public.login'))

        # default: basic profile update
        submitted_username = request.form.get('username')
        if submitted_username is not None:
            valid, result = validate_username(submitted_username)
            if not valid:
                flash(result, 'error')
                return redirect(url_for('user.profile'))
            if result != current_user.username:
                flash('用户名不可更改', 'error')
                return redirect(url_for('user.profile'))

        # 验证年龄
        valid, result = validate_age(request.form.get('age'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('user.profile'))
        age = result

        # 验证性别
        valid, result = validate_gender(request.form.get('gender'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('user.profile'))
        gender = result

        # 清理社区输入并校验
        community_value = sanitize_input(request.form.get('community'), max_length=100)
        community = normalize_location_name(community_value)

        # 验证邮箱
        valid, result = validate_email(request.form.get('email'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('user.profile'))
        email = result
        duplicate_email = None
        if email:
            duplicate_email = User.query.filter(
                User.id != current_user.id,
                db.func.lower(User.email) == email.lower()
            ).first()
        if duplicate_email:
            flash('该邮箱已被其他账号使用，请更换邮箱。', 'error')
            return redirect(url_for('user.profile'))

        current_user.age = age
        current_user.gender = gender
        # P10：community = 定位/展示，可自改；authorized_community = ACL，仅 admin
        # 忽略客户端提交的 authorized_community（防 mass-assignment）
        current_user.community = community
        current_user.email = email

        # 更新密码
        # 密码更新已拆分到 form_id=password

        # 更新慢性病信息
        has_chronic = request.form.get('has_chronic_disease') == 'on'
        current_user.has_chronic_disease = has_chronic

        if has_chronic:
            chronic_diseases = request.form.getlist('chronic_diseases')
            # 清理慢性病输入
            chronic_diseases = [sanitize_input(d, max_length=50) for d in chronic_diseases if d]
            current_user.chronic_diseases = json.dumps(chronic_diseases)
        else:
            current_user.chronic_diseases = None

        # 试点推送设置
        wx_uid = sanitize_input(request.form.get('wxpusher_uid'), max_length=80)
        current_user.wxpusher_uid = (wx_uid.strip() if isinstance(wx_uid, str) else None) or None
        push_enabled = request.form.get('push_enabled') == 'on'
        if push_enabled and not current_user.wxpusher_uid:
            push_enabled = False
            flash('已关闭自动推送：需要先填写微信提醒接收码', 'warning')
        current_user.push_enabled = bool(push_enabled)

        try:
            db.session.commit()
        except IntegrityError:
            # 并发更新时仍以数据库唯一约束为最终防线。
            db.session.rollback()
            flash('该邮箱已被其他账号使用，请更换邮箱。', 'error')
            return redirect(url_for('user.profile'))
        logger.info("用户更新个人信息: %s", current_user.username)
        flash('个人信息更新成功', 'success')
        return redirect(url_for('user.profile'))

    communities = Community.query.all()
    chronic_diseases_list = safe_json_loads(current_user.chronic_diseases, [])

    last_api_token_plain = session.pop('last_api_token_plain', None)
    return render_template(
        'profile.html',
        communities=communities,
        chronic_diseases_list=chronic_diseases_list,
        last_api_token_plain=last_api_token_plain
    )


def update_location():
    """更新当前位置"""
    location = sanitize_input(request.form.get('location'), max_length=100)
    if not location:
        flash('请填写有效的地点', 'error')
        return redirect(_safe_referrer_or_dashboard())

    normalized = normalize_location_name(location)
    if normalized != location:
        flash(f'未识别的地点，已自动调整为 {normalized}', 'error')

    if is_guest_user(current_user):
        profile = build_guest_profile()
        profile['community'] = normalized
        session['guest_profile'] = profile
    else:
        # P10：定位只写 community；ACL 看 authorized_community，横向越权已拆字段
        current_user.community = normalized
        db.session.commit()

    flash(f'定位已更新为 {normalized}', 'success')
    return redirect(_safe_referrer_or_dashboard())
