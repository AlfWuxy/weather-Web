"""网页试点事件的身份校验和写入。"""
from flask import jsonify, request
from flask_login import current_user, login_required
from core.db_models import FamilyMember, Pair
from core.usage import PILOT_EVENT_TYPES, log_usage_event
from core.input_limits import validate_event_meta
from utils.error_handlers import handle_api_exception
from utils.validators import sanitize_input
from .responses import INPUT_EXCEPTIONS, SERVICE_EXCEPTIONS, logger


@login_required
def usage_event():
    """Write pilot usage event (server-side validation, CSRF-protected)."""
    try:
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({'success': False, 'error': 'invalid_payload'}), 400
        event_type = sanitize_input(payload.get('event_type'), max_length=50) or ''
        if event_type not in PILOT_EVENT_TYPES:
            return jsonify({'success': False, 'error': 'invalid event_type'}), 400

        pair_id = payload.get('pair_id')
        member_id = payload.get('member_id')
        source = 'web'
        try:
            meta = validate_event_meta(payload.get('meta'))
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400

        resolved_pair_id = None
        if pair_id is not None:
            try:
                pair_id_int = int(pair_id)
            except Exception:
                pair_id_int = None
            if pair_id_int:
                q = Pair.query.filter_by(id=pair_id_int)
                if getattr(current_user, 'role', None) != 'admin':
                    q = q.filter_by(caregiver_id=current_user.id)
                pair = q.first()
                if pair:
                    resolved_pair_id = pair.id

        resolved_member_id = None
        if member_id is not None:
            try:
                member_id_int = int(member_id)
            except Exception:
                member_id_int = None
            if member_id_int:
                member = FamilyMember.query.filter_by(id=member_id_int, user_id=current_user.id).first()
                if member:
                    resolved_member_id = member.id

        log_usage_event(
            event_type,
            user_id=current_user.id,
            pair_id=resolved_pair_id,
            member_id=resolved_member_id,
            source=source,
            meta=meta,
        )
        return jsonify({'success': True})
    except RecursionError:
        return jsonify({'success': False, 'error': 'meta_too_deep'}), 400
    except INPUT_EXCEPTIONS as exc:
        return handle_api_exception(exc, "usage event 参数错误", log=logger, status_code=400)
    except SERVICE_EXCEPTIONS as exc:
        return handle_api_exception(exc, "usage event 写入失败", log=logger)
