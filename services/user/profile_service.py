# -*- coding: utf-8 -*-
"""Profile and assessment routes."""
import json
import logging
import math
from urllib.parse import urlparse

from flask import current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user
from sqlalchemy.exc import SQLAlchemyError

from core.analytics import get_high_risk_streak
from core.db_models import ApiToken, Community, HealthRiskAssessment
from core.extensions import db
from core.guest import (
    get_guest_assessment, guest_experience_error_response, is_guest_user,
    update_guest_profile,
)
from core.health_assessment import SCREENING_QUESTIONS
from services.guest_experience import GuestExperienceError, save_guest_assessment
from core.notifications import create_notification
from core.security import hash_identifier
from core.time_utils import utcnow
from core.usage import api_token_ttl_days, create_api_token, revoke_api_tokens
from core.weather import (
    ensure_user_location_valid,
    get_weather_with_cache,
    is_qweather_online_weather,
    normalize_location_name,
)
from utils.parsers import json_or_none, parse_finite_number, safe_json_loads
from utils.validators import (
    sanitize_input,
    validate_age,
    validate_email,
    validate_gender,
    validate_password
)

logger = logging.getLogger(__name__)


def _personal_weather_available(weather_data):
    """个人评估只接受来源明确且温度可计算的真实和风天气。"""
    if not is_qweather_online_weather(weather_data):
        return False
    try:
        temperature = float(weather_data.get('temperature'))
    except (AttributeError, TypeError, ValueError):
        return False
    return math.isfinite(temperature)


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


def _display_score(value):
    """旧记录越界或缺失时不推测分值，保留整数的显示格式。"""
    score = parse_finite_number(value)
    if score is None or not 0 <= score <= 100:
        return '--'
    return value if type(value) is int else round(score, 1)


def _saved_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _assessment_fields(value, *, numbers=(), texts=()):
    """只取页面所需字段；有效的数字文本保留原精度和写法。"""
    if not isinstance(value, dict):
        return {}
    fields = {key: value[key] for key in numbers if parse_finite_number(value.get(key)) is not None}
    for key in texts:
        text = _saved_text(value.get(key))
        if text is not None:
            fields[key] = text
    return fields


def _assessment_paths(rows):
    paths = []
    if not isinstance(rows, list):
        return paths
    for row in rows:
        if not isinstance(row, dict):
            continue
        path = _assessment_fields(row, numbers=('score', 'contribution'), texts=('name',))
        stored_weight = row.get('weight')
        weight = parse_finite_number(stored_weight)
        if weight is not None and 0 <= weight <= 1:
            # 沿用旧页面对整型、浮点权重各自的显示精度。
            percent = stored_weight * 100 if isinstance(stored_weight, int) else round(weight * 100, 1)
            path['weight_label'] = f'{percent}%'
        if path:
            paths.append(path)
    return paths


def _assessment_community(value):
    if not isinstance(value, dict):
        return {}
    community = _assessment_fields(
        value, numbers=('vulnerability_index', 'cases_30d', 'burden_per_1000'),
        texts=('community', 'vulnerability_level', 'source', 'vulnerability_source'),
    )
    # 老记录缺少可用性标记或显式保存 null 时沿用数值，其他情况须明确为布尔真值。
    available = value.get('burden_available')
    if available is not None and available is not True:
        community.pop('burden_per_1000', None)
    warnings = value.get('warnings')
    community['has_warnings'] = isinstance(warnings, list) and any(_saved_text(item) for item in warnings)
    return community


def _assessment_academic_summary(raw_explain):
    """读取评估当时保存的摘要，供普通账号和游客的结果页使用。"""
    explain = safe_json_loads(raw_explain, {}) if raw_explain else {}
    academic = explain.get('academic_profile') if isinstance(explain, dict) else None
    if not isinstance(academic, dict):
        academic = {}

    weather = _assessment_fields(academic.get('weather'), numbers=('temperature', 'humidity'),
                                 texts=('weather_condition', 'condition'))
    weather['weather_condition'] = weather.get('weather_condition') or weather.get('condition') or '本次评估摘要缺少天气状况'
    return {
        'weather': weather,
        'risk_interval': _assessment_fields(academic.get('risk_interval'), numbers=('low', 'high'), texts=('label',)),
        'fusion_breakdown': _assessment_fields(
            academic.get('fusion_breakdown'), numbers=('path_fused_score', 'chronic_overall_score',
                                                       'contribution_total', 'final_score'),
        ),
        'impact_likelihood': _assessment_fields(
            academic.get('impact_likelihood'),
            numbers=('impact_score', 'likelihood_raw_score', 'certainty_adjustment', 'likelihood_score', 'matrix_score'),
            texts=('impact_bucket', 'likelihood_bucket'),
        ),
        'community_context': _assessment_community(academic.get('community_context')),
        'model_paths': _assessment_paths(academic.get('model_paths')),
    }


def _assessment_recommendations(items):
    """从模板受限解析后的数组中按保存顺序读取新旧建议。"""
    advice = []
    if not isinstance(items, list):
        return advice
    for item in items:
        if isinstance(item, dict):
            text = _saved_text(item.get('advice'), item.get('description'), item.get('category'))
        else:
            text = _saved_text(item)
        if text:
            advice.append(text)
            if len(advice) == 4:
                break
    return advice


def health_assessment():
    """健康风险评估"""
    if request.method == 'POST':
        try:
            # 执行风险评估（多路径融合版）
            from services.health_risk_service import HealthRiskService

            # 计算期间资料改变时，不把旧资料评估写回新状态。
            guest_assessment_version = (
                current_user.experience_version if is_guest_user(current_user) else None
            )
            user_location = ensure_user_location_valid()
            weather_data, _ = get_weather_with_cache(user_location)
            if not _personal_weather_available(weather_data):
                flash(
                    '天气正在更新，本次评估暂未完成。请稍后再试；身体明显不适时请及时就医。',
                    'warning'
                )
                return redirect(url_for('user.health_assessment'))
            health_service = HealthRiskService()

            # 构建用户健康档案
            user_health_profile = {
                'age': current_user.age or 30,
                'gender': current_user.gender or '未知',
                'community': current_user.community or '',
                'has_chronic_disease': current_user.has_chronic_disease or False,
                'chronic_diseases': safe_json_loads(current_user.chronic_diseases, [])
            }

            # 网页沿用原有的文本清理与长度限制；评分服务统一识别选项、补齐跳过的题目。
            screening = {
                question.name: sanitize_input(request.form.get(question.name), max_length=20)
                for question in SCREENING_QUESTIONS
            }

            risk_result = health_service.assess_personal_weather_health_risk(
                user_health_profile,
                weather_data,
                screening=screening
            )

            recommendations = risk_result.get('recommendations', [])
            disease_risks = risk_result.get('disease_risks', {})

            explain_payload = {
                'explain': risk_result.get('explain', {}),
                'rule_version': risk_result.get('rule_version'),
                'triggered_rules': risk_result.get('triggered_rules', []),
                'academic_profile': {
                    'model_version': risk_result.get('model_version'),
                    'risk_interval': risk_result.get('risk_interval', {}),
                    'risk_probabilities': risk_result.get('risk_probabilities', {}),
                    'high_risk_probability': risk_result.get('high_risk_probability'),
                    'cap_semantics': risk_result.get('cap_semantics', {}),
                    'impact_likelihood': risk_result.get('impact_likelihood', {}),
                    'model_paths': risk_result.get('model_paths', []),
                    'fusion_breakdown': risk_result.get('fusion_breakdown', {}),
                    'component_scores': risk_result.get('component_scores', {}),
                    'community_context': risk_result.get('community_context', {}),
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
                    weather_condition=json.dumps(weather_data),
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
                            message='今日天气对健康影响较大，建议减少外出并加强防护。',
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
            logger.exception("健康风险评估失败")
            flash('评估过程出现异常，请稍后重试。', 'error')

        return redirect(url_for('user.health_assessment'))

    latest_assessment = None
    if is_guest_user(current_user):
        try:
            latest_assessment = get_guest_assessment()
        except GuestExperienceError as exc:
            return guest_experience_error_response(exc)
    else:
        latest_assessment = HealthRiskAssessment.latest_for_user(current_user.id, include_score_and_date=True)
    return render_template(
        'health_assessment.html',
        questions=SCREENING_QUESTIONS,
        assessment=latest_assessment,
        assessment_score=_display_score(latest_assessment.risk_score) if latest_assessment else '--',
        recommendation_texts=_assessment_recommendations,
        assessment_academic=_assessment_academic_summary(latest_assessment.explain) if latest_assessment else {},
    )


def _save_profile_form(*, basic, push):
    """只提交本次表单负责的字段，兼容明确同时提交资料与推送的旧调用。"""
    disabled_without_uid = False
    if push:
        enabled = request.form.get('push_enabled') == 'on'
        current_user.set_push_preferences(request.form.get('wxpusher_uid'), enabled)
        disabled_without_uid = enabled and not current_user.push_enabled

    try:
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        logger.warning("账户设置保存失败: %s", type(exc).__name__)
        flash('设置保存失败，请稍后重试。', 'error')
    else:
        if basic:
            logger.info("用户更新个人信息: %s", current_user.username)
            flash('个人信息更新成功', 'success')
        if disabled_without_uid:
            flash('已关闭自动推送：需要先填写 WxPusher UID', 'warning')
        elif not basic:
            flash('推送设置已保存', 'success')
    return redirect(url_for('user.profile'))


def profile():
    """个人设置"""
    if is_guest_user(current_user):
        return redirect(url_for('guest_experience.page', view='profile'))
    # 用建号时间区分可能复用的账号编号；旧行缺时间时使用其用户名，仅向网页返回摘要。
    created = current_user.created_at
    generation = created.isoformat() if created is not None else current_user.username
    owner_marker = hash_identifier(f'profile-form:{current_user.id}:{generation}')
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

        # 旧标签页只可提示重新填写；写入对象始终取自当前已登录身份。
        form_owner = request.form.get('profile_owner_id')
        if form_owner is not None and form_owner != owner_marker:
            flash('账号已切换，本次修改未保存。请重新填写当前账号的设置。', 'warning')
            return redirect(url_for('user.profile'))

        # 新网页的两张表单各自保存；旧客户端只有明确提交推送字段时才更新推送。
        legacy_push = form_id == 'basic' and not {'wxpusher_uid', 'push_enabled'}.isdisjoint(request.form)
        basic_fields = {'age', 'gender', 'community', 'email', 'has_chronic_disease', 'chronic_diseases'}
        if form_id == 'push' and 'wxpusher_uid' not in request.form:
            flash('未收到接收码字段，请刷新后重试。', 'error')
            return redirect(url_for('user.profile'))
        if form_id == 'push' or (legacy_push and basic_fields.isdisjoint(request.form)):
            return _save_profile_form(basic=False, push=True)

        valid, age = validate_age(request.form.get('age'))
        if not valid:
            flash(age, 'error')
            return redirect(url_for('user.profile'))
        valid, gender = validate_gender(request.form.get('gender'))
        if not valid:
            flash(gender, 'error')
            return redirect(url_for('user.profile'))
        valid, email = validate_email(request.form.get('email'))
        if not valid:
            flash(email, 'error')
            return redirect(url_for('user.profile'))

        community_value = sanitize_input(request.form.get('community'), max_length=100)
        current_user.community = normalize_location_name(community_value)
        current_user.age = age
        current_user.gender = gender
        current_user.email = email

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

        return _save_profile_form(basic=True, push=legacy_push)

    communities = Community.query.all()
    chronic_diseases_list = safe_json_loads(current_user.chronic_diseases, [])

    last_api_token_plain = session.pop('last_api_token_plain', None)
    return render_template(
        'profile.html',
        profile_form_owner=owner_marker,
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
