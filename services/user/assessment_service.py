"""个人天气健康评估。正式账号写入数据库，游客只保存临时快照。"""
import json
import logging

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user

from core.analytics import get_high_risk_streak
from core.db_models import HealthRiskAssessment
from core.extensions import db
from core.guest import get_guest_assessment, guest_experience_error_response, is_guest_user
from core.health_assessment import SCREENING_QUESTIONS
from core.notifications import create_notification
from core.time_utils import utcnow
from core.weather import ensure_user_location_valid, get_weather_with_cache
from core.weather_values import is_qweather_online_weather
from services.assessment_summary import assessment_summary
from services.guest_experience import GuestExperienceError, save_guest_assessment
from utils.parsers import json_or_none, safe_json_loads
from utils.validators import sanitize_input

logger = logging.getLogger(__name__)


def _saved_fields(risk_result):
    """两种存储共用同一份快照字段，未声明的模型内部信息不写入。"""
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
    return {
        'risk_score': risk_result['risk_score'],
        'risk_level': risk_result['risk_level'],
        'recommendations': json.dumps(risk_result.get('recommendations', []), ensure_ascii=False),
        'explain': json_or_none(explain_payload),
    }


def _notify_after_commit(risk_level):
    if not current_app.config.get('FEATURE_NOTIFICATIONS'):
        return
    if risk_level == '高风险':
        create_notification(
            current_user.id,
            title='健康风险偏高',
            message='今日天气对健康影响较大，建议减少外出并加强防护。',
            level='warning',
            category='risk',
            action_url=url_for('user.health_assessment'),
            raise_on_error=True,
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
            action_url=url_for('user.health_assessment'),
            raise_on_error=True,
        )


def _submit_assessment():
    # 执行风险评估（多路径融合版）
    from services.health_risk_service import HealthRiskService

    # 计算期间资料改变时，不把旧资料评估写回新状态。
    guest = is_guest_user(current_user)
    guest_assessment_version = current_user.experience_version if guest else None
    user_location = ensure_user_location_valid()
    weather_data, _ = get_weather_with_cache(user_location)
    if not is_qweather_online_weather(weather_data):
        flash(
            '天气正在更新，本次评估暂未完成。请稍后再试；身体明显不适时请及时就医。',
            'warning'
        )
        return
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

    assessed_at = utcnow()
    fields = _saved_fields(risk_result)
    if guest:
        save_guest_assessment(
            current_user.id,
            {'assessment_date': assessed_at.isoformat(), **fields},
            expected_version=guest_assessment_version,
        )
        flash('体验评估已完成，结果在本次两小时体验期间临时保留。', 'success')
        return

    db.session.add(HealthRiskAssessment(
        user_id=current_user.id,
        assessment_date=assessed_at,
        weather_condition=json.dumps(weather_data),
        disease_risks=json.dumps(risk_result.get('disease_risks', {}), ensure_ascii=False),
        **fields,
    ))
    db.session.commit()
    try:
        _notify_after_commit(fields['risk_level'])
    except Exception as exc:
        # 已保存的评估和提醒各自提交，此处只回滚尚未提交的提醒事务。
        db.session.rollback()
        logger.warning("评估保存后提醒处理失败: %s", type(exc).__name__)
        flash('评估已保存，提醒处理未能全部确认。', 'warning')
    else:
        flash('健康风险评估完成', 'success')


def health_assessment():
    if request.method == 'POST':
        try:
            _submit_assessment()
        except GuestExperienceError as exc:
            return guest_experience_error_response(exc)
        except Exception as exc:
            db.session.rollback()
            logger.error("健康风险评估失败: %s", type(exc).__name__)
            flash('评估过程出现异常，请稍后重试。', 'error')

        return redirect(url_for('user.health_assessment'))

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
        assessment=assessment_summary(latest_assessment),
    )
