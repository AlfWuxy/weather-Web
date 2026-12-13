"""都昌乡镇天气对照页。客户端自行选择出行时段。"""
from math import ceil

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import current_user, login_required

from core.extensions import limiter
from core.hourly_reference import validate_reference
from core.hourly_reference_points import POINTS
from core.security import rate_limit_key, reject_guest
from core.time_utils import utcnow
from services.hourly_reference_service import HourlyReferenceStore

bp = Blueprint('trip_reference', __name__)


@bp.record_once
def _register(state):
    state.app.extensions['trip_reference_store'] = HourlyReferenceStore()


@bp.after_request
def _no_store(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@bp.get('/trip-reference')
@login_required
def index():
    """预览页面不请求天气，选好公开参考点再查。"""
    choices = request.args.getlist('point')
    chosen = choices[0] if len(choices) == 1 else None
    return render_template('trip_reference.html', points=POINTS.values(), current_location='按乡镇查询',
                           chosen=chosen if chosen in POINTS else None, farm=request.args.getlist("view") == ["farm"])


@bp.get('/api/v1/trip-reference')
@reject_guest
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_WEATHER', '120 per minute'), key_func=rate_limit_key)
def hourly():
    """只接受一个公开点代码。无效输入、未登录及游客均不查询供应商。"""
    if not current_user.is_authenticated:
        return jsonify(success=False, error='login_required'), 401
    code = request.args.get('point')
    if request.method != 'GET' or code not in POINTS or request.query_string != f'point={code}'.encode('ascii'):
        return jsonify(success=False, error='invalid_reference'), 400
    data = current_app.extensions['trip_reference_store'].get(code)
    served_at = utcnow()
    if not validate_reference(data, code=code, now=served_at):
        return jsonify(success=False, error='reference_unavailable'), 503
    response = jsonify(success=True, data=data)
    # 复用本次核验时间，缓存命中也重新计时。毫秒向上取整，避免延长有效期。
    response.headers['X-Trip-Served-At-Ms'] = str(ceil(served_at.timestamp() * 1000))
    return response
