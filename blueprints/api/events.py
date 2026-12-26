"""网页试点事件的身份校验和写入。"""
from flask import jsonify, request
from flask_login import current_user, login_required
from core.usage import record_client_event
from utils.error_handlers import handle_api_exception
from .responses import INPUT_EXCEPTIONS, SERVICE_EXCEPTIONS, logger


@login_required
def usage_event():
    """Write pilot usage event (server-side validation, CSRF-protected)."""
    try:
        payload = request.get_json(silent=True) or {}
        error = record_client_event(
            payload, user_id=current_user.id, source='web', role=getattr(current_user, 'role', None),
        )
        if error:
            # 网页客户端沿用带空格的历史错误码。
            return jsonify({'success': False, 'error': 'invalid event_type' if error == 'invalid_event_type' else error}), 400
        return jsonify({'success': True})
    except RecursionError:
        return jsonify({'success': False, 'error': 'meta_too_deep'}), 400
    except INPUT_EXCEPTIONS as exc:
        return handle_api_exception(exc, "usage event 参数错误", log=logger, status_code=400)
    except SERVICE_EXCEPTIONS as exc:
        return handle_api_exception(exc, "usage event 写入失败", log=logger)
