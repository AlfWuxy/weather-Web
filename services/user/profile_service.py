# -*- coding: utf-8 -*-
"""Profile and assessment routes."""
import json
import logging
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from flask import current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user

from core.analytics import get_high_risk_streak
from core.constants import DEFAULT_CITY_LABEL
from core.db_models import ApiToken, Community, HealthRiskAssessment
from core.extensions import db
from core.guest import (
    get_guest_assessment, guest_experience_error_response, is_guest_user,
    update_guest_profile,
)
from services.assessment_history import assessment_community, history_context
from services.assessment_guidance import (
    checked_profile, complete_assessment, partial_guidance, personal_inputs,
)
from services.assessment_inputs import check_screening
from services.guest_experience import GuestExperienceError, save_guest_assessment
from core.notifications import create_notification
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import api_token_ttl_days, create_api_token, revoke_api_tokens
from core.weather import (
    get_weather_with_cache,
    normalize_location_name,
)
from utils.parsers import json_or_none, safe_json_loads
from utils.validators import (
    sanitize_input,
    validate_age,
    validate_email,
    validate_gender,
    validate_password
)

logger = logging.getLogger(__name__)


def _safe_referrer_or_dashboard():
    referrer = request.referrer or ''
    fallback = url_for('user.user_dashboard')
    if not referrer or '\r' in referrer or '\n' in referrer:
        return fallback
    parsed = urlparse(referrer)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme not in ('http', 'https') or parsed.netloc != request.host:
            return fallback
        path = parsed.path or fallback
        if parsed.query:
            path = f'{path}?{parsed.query}'
        return path
    if not referrer.startswith('/') or referrer.startswith(("//", "\\\\", "/\\")):
        return fallback
    return referrer


def _assessment_pause(reason, answers=None, weather=None):
    """中断时只返回此次状态和闭合选项，不读旧记录、不写会话。"""
    return render_template(
        'health_assessment.html', assessment=None, assessment_pause=reason,
        selected_answers=answers or {},
        assessment_plan=partial_guidance(answers, weather) if answers else None,
    )


def _assessment_stamp(record):
    """账号数据库时间按 UTC 存储，页面显示都昌当地时间。"""
    try:
        stamp = ensure_utc_aware(record.assessment_date)
        if stamp and stamp <= utcnow():
            return stamp.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M')
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    return None


def health_assessment():
    """健康风险评估"""
    if request.method == 'POST':
        screening = None
        try:
            check = check_screening(request.form)
            if check.status != 'complete':
                return _assessment_pause(check.status, check.answers)
            screening = check.answers

            # 不适提示独立于地点、天气和模型的可用性。
            from services.health_risk_service import HealthRiskService

            # 计算期间资料改变时，不把旧资料评估写回新状态。
            guest_assessment_version = (
                current_user.experience_version if is_guest_user(current_user) else None
            )
            # 本站只提供县级天气。评估不能覆盖账号位置，不能将缺失资料默认为健康。
            weather_data, _ = get_weather_with_cache(DEFAULT_CITY_LABEL)
            weather, reason = personal_inputs(weather_data)
            if reason:
                return _assessment_pause(reason, screening, weather_data)
            profile = checked_profile({
                'age': current_user.age, 'gender': current_user.gender, 'community': current_user.community,
                'has_chronic_disease': current_user.has_chronic_disease,
                'chronic_diseases': current_user.chronic_diseases,
            })
            if not profile:
                return _assessment_pause('profile', screening, weather_data)
            risk_result = HealthRiskService().assess_personal_weather_health_risk(
                profile, weather, screening=screening
            )
            if not complete_assessment(risk_result):
                reason = risk_result.get('reason') if isinstance(risk_result, dict) else None
                reason = reason if reason in ('profile', 'community', 'weather', 'air', 'wind') else 'model'
                return _assessment_pause(reason, screening, weather_data)
            # 计算可能跨过零点或有效期，写入前再核一次。只留实际使用的天气字段。
            weather, reason = personal_inputs(weather)
            if reason:
                return _assessment_pause(reason, screening, weather_data)
            weather.pop('weather_point_hash', None)
            recommendations = risk_result.get('recommendations', [])
            disease_risks = risk_result.get('disease_risks', {})

            explain_payload = {
                'explain': risk_result.get('explain', {}),
                'rule_version': risk_result.get('rule_version'),
                'triggered_rules': risk_result.get('triggered_rules', []),
                'academic_profile': {
                    'model_version': risk_result.get('model_version'),
                    'path_sensitivity': risk_result.get('path_sensitivity'),
                    'probability_status': 'disabled_uncalibrated',
                    'risk_interval': risk_result.get('risk_interval', {}),
                    'risk_probabilities': risk_result.get('risk_probabilities', {}),
                    'high_risk_probability': risk_result.get('high_risk_probability'),
                    'cap_semantics': risk_result.get('cap_semantics', {}),
                    'impact_likelihood': risk_result.get('impact_likelihood', {}),
                    'model_paths': risk_result.get('model_paths', []),
                    'fusion_breakdown': risk_result.get('fusion_breakdown', {}),
                    'component_scores': {key: value for key, value in risk_result.get('component_scores', {}).items()
                                         if key != '社区病例负担'},
                    'community_context': assessment_community(risk_result.get('community_context', {})),
                    'screening': risk_result.get('screening', {}),
                    'weather': risk_result.get('weather', {}),
                    'methodology': risk_result.get('methodology', []),
                    'rr_breakdown': risk_result.get('rr_breakdown', {})
                }
            }

            if is_guest_user(current_user):
                assessment_payload = {
                    'assessment_date': utcnow().isoformat(),
                    'risk_score': risk_result['risk_score'],
                    'risk_level': risk_result['risk_level'],
                    'recommendations': json.dumps(recommendations, ensure_ascii=False),
                    'explain': json_or_none(explain_payload)
                }
                save_guest_assessment(
                    current_user.id,
                    assessment_payload,
                    expected_version=guest_assessment_version,
                )
                flash('体验评估已完成，结果在本次两小时体验期间临时保留。', 'success')
            else:
                # 保存评估记录
                assessment = HealthRiskAssessment(
                    user_id=current_user.id,
                    assessment_date=utcnow(),
                    # 旧列上限 100 字符。完整天气只保留在经校验的解释字段。
                    weather_condition=json.dumps(
                        {key: weather[key] for key in ('temperature', 'humidity')},
                        separators=(',', ':'), allow_nan=False,
                    ),
                    risk_score=risk_result['risk_score'],
                    risk_level=risk_result['risk_level'],
                    disease_risks=json.dumps(disease_risks, ensure_ascii=False),
                    recommendations=json.dumps(recommendations, ensure_ascii=False),
                    explain=json_or_none(explain_payload)
                )

                db.session.add(assessment)
                db.session.commit()

                if current_app.config.get('FEATURE_NOTIFICATIONS'):
                    if risk_result['risk_level'] == '高风险':
                        create_notification(
                            current_user.id,
                            title='健康风险偏高',
                            message='本次天气参考分较高，出发前请再核对天气和接送安排。',
                            level='warning',
                            category='risk',
                            action_url=url_for('user.health_assessment')
                        )
                    streak = get_high_risk_streak(current_user.id)
                    threshold_days = current_app.config.get('NOTIFICATION_ESCALATION_DAYS', 3)
                    if threshold_days and streak >= threshold_days:
                        create_notification(
                            current_user.id,
                            title='高风险持续提醒',
                            message=f'已连续{streak}天高风险，建议联系家属或村医协助。',
                            level='danger',
                            category='risk',
                            action_url=url_for('user.health_assessment')
                        )

                flash('健康风险评估完成', 'success')
        except GuestExperienceError as exc:
            return guest_experience_error_response(exc)
        except Exception:
            db.session.rollback()
            logger.warning('健康评估暂不可用')
            return _assessment_pause('unavailable', screening)

        return redirect(url_for('user.health_assessment'))

    latest_assessment = None
    if is_guest_user(current_user):
        try:
            latest_assessment = get_guest_assessment()
        except GuestExperienceError as exc:
            return guest_experience_error_response(exc)
    else:
        records = HealthRiskAssessment.query.filter_by(user_id=current_user.id)
        latest_assessment = records.filter(HealthRiskAssessment.assessment_date <= utcnow()).order_by(
            HealthRiskAssessment.assessment_date.desc(), HealthRiskAssessment.id.desc()
        ).first()
        if not latest_assessment and records.first():
            return _assessment_pause('unknown_date')

    stamp = _assessment_stamp(latest_assessment) if latest_assessment else None
    if latest_assessment and not stamp:
        return _assessment_pause('unknown_date')
    return render_template(
        'health_assessment.html', assessment=latest_assessment, assessment_stamp=stamp,
        **history_context(latest_assessment)
    )


def profile():
    """个人设置"""
    if is_guest_user(current_user):
        return redirect(url_for('guest_experience.page', view='profile'))
    if request.method == 'POST':
        form_id = sanitize_input(request.form.get('form_id'), max_length=30) or 'basic'

        if form_id in ('revoke_api_token', 'revoke_all_api_tokens'):
            token_id = request.form.get('token_id', type=int)
            if form_id == 'revoke_api_token' and token_id is None:
                flash('凭证不存在', 'error')
                return redirect(url_for('user.profile'))
            revoke_api_tokens(current_user.id, token_id if form_id == 'revoke_api_token' else None)
            db.session.commit()
            session.pop('last_api_token_plain', None)
            flash('绑定凭证已撤销', 'success')
            return redirect(url_for('user.profile'))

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
            new_password = request.form.get('new_password')
            if not old_password:
                flash('请输入当前密码', 'error')
                return redirect(url_for('user.profile'))
            if not current_user.check_password(old_password):
                flash('当前密码不正确', 'error')
                return redirect(url_for('user.profile'))
            if new_password:
                valid, result = validate_password(new_password)
                if not valid:
                    flash(result, 'error')
                    return redirect(url_for('user.profile'))
                current_user.set_password(result)
                db.session.commit()
                session.pop('last_api_token_plain', None)
                flash('密码已更新，所有小程序绑定凭证已撤销', 'success')
            else:
                flash('未填写新密码', 'info')
            return redirect(url_for('user.profile'))

        # default: basic profile update
        # 验证年龄
        valid, result = validate_age(request.form.get('age'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('user.profile'))
        current_user.age = result

        # 验证性别
        valid, result = validate_gender(request.form.get('gender'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('user.profile'))
        current_user.gender = result

        # 清理社区输入并校验
        community_value = sanitize_input(request.form.get('community'), max_length=100)
        current_user.community = normalize_location_name(community_value)

        # 验证邮箱
        valid, result = validate_email(request.form.get('email'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('user.profile'))
        current_user.email = result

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
            flash('已关闭自动推送：需要先填写 WxPusher UID', 'warning')
        current_user.push_enabled = bool(push_enabled)

        db.session.commit()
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
        last_api_token_plain=last_api_token_plain,
        api_token_ttl_days=api_token_ttl_days(),
        api_tokens=ApiToken.query.filter_by(user_id=current_user.id).order_by(ApiToken.created_at.desc()).all()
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
        try:
            update_guest_profile({'community': normalized})
        except GuestExperienceError as exc:
            return guest_experience_error_response(exc)
    else:
        current_user.community = normalized
        db.session.commit()

    flash(f'定位已更新为 {normalized}', 'success')
    return redirect(_safe_referrer_or_dashboard())
