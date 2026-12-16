"""网页问答及其通知、配额和错误响应。"""
from flask import current_app, jsonify, request
from flask_login import current_user, login_required
from core.notifications import create_notification
from core.security import rate_limit_key
from core.extensions import limiter
from core.resource_budget import ResourceBudgetUnavailable, ResourceLimitError
from utils.error_handlers import handle_api_exception
from utils.validators import sanitize_input
from .responses import API_EXCEPTIONS, logger


@login_required
@limiter.shared_limit(lambda: current_app.config.get('RATE_LIMIT_AI', '30 per hour'), scope='ai', key_func=rate_limit_key)
def ai_ask():
    """AI问答接口"""
    try:
        from services.ai_question_service import AIQuestionService
        data = request.get_json() or {}

        question = data.get('question', '')
        # 降低 AI 问答最大长度，防止滥用和费用激增
        # 可通过环境变量 AI_QUESTION_MAX_LENGTH 覆盖（默认 800）
        max_question_len = current_app.config.get('AI_QUESTION_MAX_LENGTH', 800)
        question = sanitize_input(question, max_length=max_question_len)
        model = data.get('model')

        allowed_models = current_app.config.get('AI_ALLOWED_MODELS', [])
        if model not in allowed_models:
            return jsonify({'success': False, 'error': '模型不可用'})
        if not question:
            return jsonify({'success': False, 'error': '问题不能为空'})

        api_key = current_app.config.get('SILICONFLOW_API_KEY')
        api_base = current_app.config.get('SILICONFLOW_API_BASE')
        service = AIQuestionService(
            api_key,
            api_base,
            allowed_models,
            connect_timeout=current_app.config.get('AI_CONNECT_TIMEOUT', 8),
            read_timeout=current_app.config.get('AI_READ_TIMEOUT', 60),
            retries=current_app.config.get('AI_REQUEST_RETRIES', 1),
            max_tokens=current_app.config.get('AI_MAX_TOKENS', 800)
        )
        answer = service.ask(question, model, user_id=current_user.id)
        triage = None
        if current_app.config.get('FEATURE_EMERGENCY_TRIAGE'):
            from services.emergency_triage import triage_symptoms
            triage = triage_symptoms(question)
            if triage.get('is_emergency'):
                create_notification(
                    current_user.id,
                    title='AI问答紧急提醒',
                    message='AI问答中出现紧急症状关键词，请优先就医或联系家属。',
                    level='danger',
                    category='triage',
                    meta={'matched_keywords': triage.get('matched_keywords', [])}
                )

        payload = {'success': True, 'answer': answer}
        if triage is not None:
            payload['triage'] = triage
        return jsonify(payload)
    except ResourceLimitError:
        return jsonify({'success': False, 'error': '服务额度已用完，请稍后再试'}), 429
    except ResourceBudgetUnavailable:
        return jsonify({'success': False, 'error': '服务暂不可用'}), 503
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "AI问答失败", log=logger)
