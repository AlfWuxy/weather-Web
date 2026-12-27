# -*- coding: utf-8 -*-
"""Public and auth routes."""
import json
import logging
import secrets
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from flask import (
    Blueprint,
    flash,
    Response,
    abort,
    current_app,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from config import (
    PUSH_TRACKING_LINK_TTL_DAYS_DEFAULT,
    PUSH_TRACKING_LINK_TTL_DAYS_MAX,
    PUSH_TRACKING_LINK_TTL_DAYS_MIN,
)

from core.extensions import limiter
from core.extensions import db
from core.audit import log_audit
from core.guest import is_guest_user
from core.security import (
    rate_limit_key,
    registration_rate_limit_key,
)
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import log_usage_event
from core.db_models import AlertDelivery, CoolingResource, WeatherAlert
from core.time_utils import today_local
from services.cooling_service import (
    FEEDBACK_CODES, FEEDBACK_LABELS, compute_verify_status, feedback_context,
    record_feedback, resolve_feedback_actor,
)
from services.user.owner_write_guard import OwnerInactiveError, owner_write_guard
from services.public_service import (
    render_role_entry,
    handle_login,
    handle_register,
    handle_account_link_code,
    handle_account_link_phone,
    render_account_link_page,
    render_cooling_resources_page,
    render_public_risk_page,
    handle_guest_login,
    handle_logout,
    _handle_action_lookup,
    _handle_action_confirm,
    _handle_action_help,
    _handle_action_debrief,
    _formal_web_actions_are_read_only,
    _resolve_pair_from_session_or_code,
    _validate_pair_token_binding,
    _build_action_context,
    _resolve_action_routes,
    _render_action_page
)
from services.push.dispatch import DELIVERY_LOCAL_FAILURES
from services.heat_exposure_gis_service import (
    PUBLIC_GEOJSON_PATH,
    PUBLIC_GEOJSON_SHA256,
    load_validated_public_geojson,
)
from utils.validators import sanitize_input

logger = logging.getLogger(__name__)
bp = Blueprint('public', __name__)
SEO_FALLBACK_BASE_URL = 'https://yilaoweather.org'
PUBLIC_CONTENT_SIGNAL = 'ai-train=no, search=yes, ai-input=yes'
PUBLIC_SITEMAP_PATHS = (
    '/',
    '/risk',
    '/cooling',
    '/duchang-heat-vulnerability-map',
    '/transparency',
    '/about/trust-network',
)
PUBLIC_HEAT_GEOJSON_PATH = PUBLIC_GEOJSON_PATH
PUBLIC_COOLING_CANDIDATE_PATH = (
    Path(__file__).resolve().parent.parent
    / 'data'
    / 'cooling_resource_candidates.json'
)
ROBOTS_TXT = """User-agent: *
Content-Signal: ai-train=no, search=yes, ai-input=yes
Allow: /
Allow: /llms.txt
Disallow: /cdn-cgi/l/email-protection
Disallow: /admin
Disallow: /api/
Disallow: /mp/api/
Disallow: /dashboard
Disallow: /caregiver
Disallow: /community
Disallow: /community-risk
Disallow: /healthz
Disallow: /logout
Disallow: /profile
Disallow: /account-link
Disallow: /family-members
Disallow: /pairs
Disallow: /location
Disallow: /health-assessment
Disallow: /medication-reminders
Disallow: /health-diary
Disallow: /forecast-7day
Disallow: /ml-prediction
Disallow: /ai-qa
Disallow: /chronic-risk
Disallow: /annual-report
Disallow: /analysis/
Disallow: /alerts/
Disallow: /reports
Disallow: /guest
Disallow: /action
Disallow: /elder
Disallow: /e/
Disallow: /t/
"""


def _trusted_seo_base_url():
    """SEO 地址只能来自受信配置，绝不采用请求 Host。"""
    configured = str(
        current_app.config.get('PUBLIC_BASE_URL') or ''
    ).strip().rstrip('/')
    parsed = urlsplit(configured)
    if (
        parsed.scheme == 'https'
        and parsed.netloc
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and parsed.path in ('', '/')
        and not parsed.query
        and not parsed.fragment
    ):
        return configured
    return SEO_FALLBACK_BASE_URL


@lru_cache(maxsize=8)
def _read_public_preview_json(path_value, mtime_ns):
    """按文件版本缓存公开数据，返回值仍需由调用方裁剪。"""
    del mtime_ns
    return json.loads(Path(path_value).read_text(encoding='utf-8'))


def _read_versioned_public_json(path):
    """读取项目内公开 JSON；修改后会因 mtime 自动失效。"""
    stat_result = path.stat()
    return _read_public_preview_json(str(path), stat_result.st_mtime_ns)


def _public_heat_preview_summary():
    """仅提取县域聚合统计，不把完整网格或内部路径写入 HTML。"""
    if not current_app.config.get('FEATURE_HEAT_EXPOSURE_GIS'):
        return {'available': False}
    try:
        collection = load_validated_public_geojson(PUBLIC_HEAT_GEOJSON_PATH)
        metadata = collection.get('metadata') or {}
        quality = metadata.get('quality_summary') or {}
        spatial = metadata.get('spatial_definition') or {}
        layers = metadata.get('layers') or {}
        study_period = metadata.get('study_period') or {}
        age_layer = layers.get('age65_share_pct') or {}
        temperature_layer = layers.get('q3_lst_c_mean') or {}
        if (
            collection.get('type') != 'FeatureCollection'
            or quality.get('independent_validation') != 'pass'
            or quality.get('hard_failures') != 0
        ):
            raise ValueError('public_heat_preview_not_validated')
        summary = {
            'available': True,
            'cell_count': int(spatial.get('county_center_cells') or 0),
            'positive_population_cells': int(
                spatial.get('positive_population_support_cells') or 0
            ),
            'age65_median': float(age_layer['median']),
            'age65_min': float(age_layer['min']),
            'age65_max': float(age_layer['max']),
            'temperature_median': float(temperature_layer['median']),
            'temperature_min': float(temperature_layer['min']),
            'temperature_max': float(temperature_layer['max']),
            'study_start': str(study_period.get('start') or ''),
            'study_end': str(study_period.get('end') or ''),
            'generated_at': str(metadata.get('generated_at_utc') or ''),
        }
        if summary['cell_count'] <= 0:
            raise ValueError('public_heat_preview_empty')
        return summary
    except (OSError, TypeError, ValueError, KeyError, json.JSONDecodeError):
        logger.exception('公开热暴露预览聚合数据读取失败')
        return {'available': False}


def _public_cooling_candidates():
    """公开候选预览只保留非医疗公共场所，并删除坐标与来源查询字段。"""
    from services.cooling_candidate_catalog import (
        load_cooling_candidate_catalog,
        public_candidate_previews,
    )

    return public_candidate_previews(
        load_cooling_candidate_catalog(amap_path=PUBLIC_COOLING_CANDIDATE_PATH)
    )


def _push_tracking_ttl_days():
    """读取已经由应用配置层收敛的推送链接有效期。"""
    value = current_app.config.get(
        'PUSH_TRACKING_LINK_TTL_DAYS',
        PUSH_TRACKING_LINK_TTL_DAYS_DEFAULT,
    )
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = PUSH_TRACKING_LINK_TTL_DAYS_DEFAULT
    return max(
        PUSH_TRACKING_LINK_TTL_DAYS_MIN,
        min(parsed, PUSH_TRACKING_LINK_TTL_DAYS_MAX),
    )


def _push_tracking_anchor(delivery):
    """优先使用发送时间，旧记录仅回退到更早的预警创建时间。"""
    candidate = delivery.sent_at
    if candidate is None:
        candidate = (
            db.session.query(WeatherAlert.alert_date)
            .filter(WeatherAlert.id == delivery.alert_id)
            .scalar()
        )
    if not isinstance(candidate, datetime):
        return None
    try:
        return ensure_utc_aware(candidate)
    except (OverflowError, ValueError):
        return None

HOME_EDGE_CACHE_SECONDS = 60
HOME_STALE_WHILE_REVALIDATE_SECONDS = 30


def _is_cacheable_anonymous_home():
    """仅允许无登录态、无认证 Cookie、无查询参数的首页进入边缘缓存。"""
    session_cookie_name = current_app.config.get('SESSION_COOKIE_NAME', 'session')
    remember_cookie_name = current_app.config.get('REMEMBER_COOKIE_NAME', 'remember_token')
    private_cookie_names = {session_cookie_name, remember_cookie_name} - {None, ''}
    has_private_cookie = any(name in request.cookies for name in private_cookie_names)
    return (
        request.method in {'GET', 'HEAD'}
        and not request.query_string
        and not has_private_cookie
        and not current_user.is_authenticated
    )


@bp.route('/robots.txt', endpoint='robots_txt')
def robots_txt():
    """允许搜索与 AI 爬虫抓取公开页面。"""
    body = (
        f"{ROBOTS_TXT.rstrip()}\n"
        f"Sitemap: {_trusted_seo_base_url()}/sitemap.xml\n"
    )
    response = Response(body, content_type='text/plain; charset=utf-8')
    response.headers['Cache-Control'] = 'public, max-age=300'
    response.headers['Content-Signal'] = PUBLIC_CONTENT_SIGNAL
    return response


@bp.route('/sitemap.xml', endpoint='sitemap_xml')
def sitemap_xml():
    """只公开固定匿名内容页，登录态与个人页面不进入站点地图。"""
    base_url = _trusted_seo_base_url()
    url_rows = ''.join(
        f'<url><loc>{escape(base_url + path)}</loc></url>'
        for path in PUBLIC_SITEMAP_PATHS
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f'{url_rows}</urlset>'
    )
    response = Response(
        body,
        content_type='application/xml; charset=utf-8',
    )
    response.headers['Cache-Control'] = 'public, max-age=3600'
    response.headers['Content-Signal'] = PUBLIC_CONTENT_SIGNAL
    return response


@bp.route('/llms.txt', endpoint='llms_txt')
def llms_txt():
    """提供实验性 AI 发现摘要，不把它宣称为正式网络标准。"""
    base_url = _trusted_seo_base_url()
    public_pages = (
        ('主页', '/'),
        ('今天的天气风险', '/risk'),
        ('避暑地点', '/cooling'),
        ('都昌县历史结构脆弱性地图',
         '/duchang-heat-vulnerability-map'),
        ('怎么算的', '/transparency'),
        ('为什么要家人参与', '/about/trust-network'),
    )
    page_rows = '\n'.join(
        f'- [{label}]({base_url}{path})'
        for label, path in public_pages
    )
    body = (
        '# 宜老天气通\n\n'
        '> 面向都昌县老人、家属和社区的天气风险行动服务。'
        '本文件是实验性 AI 发现摘要，不代表正式或通用的网络标准。\n\n'
        '## Public pages\n\n'
        f'{page_rows}\n\n'
        '## Discovery\n\n'
        f'- [Sitemap]({base_url}/sitemap.xml)\n'
        f'- [Robots policy]({base_url}/robots.txt)\n\n'
        '## Privacy boundary\n\n'
        '- 只抓取上方公开、县域聚合或方法说明页面。\n'
        '- 不抓取登录后页面、管理后台、API、家庭与照护关系、'
        '社区私密工作区、手机号、微信身份、绑定码或用户精确位置。\n'
        '- 地表温度不是气温、体感温度或个人医疗风险评分；'
        '页面也列出待核实的避暑地点。地点已核验只表示名称和位置经过核对，出发前请确认今天是否开放。\n'
        '- 网格展示历史结构脆弱性（人口与地表底数为 2020 年，地表温度为 2020–2024 年）；'
        '实时天气风险仅在县级展示，不据此生成实时村庄或网格风险。\n'
        '- “怎么算的”页面区分回顾性探索回测与前瞻验证；现有回顾性样本仅覆盖一个夏季，'
        '不代表生产 DLNM 或个人健康预测已获验证。\n\n'
        'English note: The map contains de-identified, modeled ~1 km '
        'research grids within Duchang County, not county-level totals '
        'or household records. Private user and community data must not '
        'be crawled.\n'
    )
    response = Response(body, content_type='text/plain; charset=utf-8')
    response.headers['Cache-Control'] = 'public, max-age=3600'
    response.headers['Content-Signal'] = PUBLIC_CONTENT_SIGNAL
    response.headers['X-Robots-Tag'] = 'index, follow'
    return response


@bp.route('/healthz', endpoint='healthz')
@limiter.exempt
def healthz():
    """仅检查应用与数据库，不读取天气或其他外部服务。"""
    try:
        db.session.execute(text('SELECT 1')).scalar_one()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception('健康检查数据库查询失败')
        response = jsonify({'status': 'unavailable'})
        response.status_code = 503
    else:
        response = jsonify({'status': 'ok'})
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    return response


@bp.route(
    '/data/duchang-heat-exposure.geojson',
    endpoint='public_heat_geojson',
)
def public_heat_geojson():
    """通过冻结摘要与完整白名单校验后提供公开研究网格。"""
    if not current_app.config.get('FEATURE_HEAT_EXPOSURE_GIS'):
        abort(404)
    try:
        load_validated_public_geojson(PUBLIC_HEAT_GEOJSON_PATH)
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        logger.exception('公开热暴露 GeoJSON 发布校验失败')
        abort(404)
    response = send_file(
        PUBLIC_HEAT_GEOJSON_PATH,
        mimetype='application/geo+json',
        as_attachment=False,
        download_name='duchang_heat_exposure_cells.geojson',
        conditional=True,
        etag=PUBLIC_GEOJSON_SHA256,
        max_age=86_400,
    )
    response.headers['Cache-Control'] = 'public, max-age=86400, immutable'
    response.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return response


@bp.route('/', endpoint='index')
def index():
    """首页"""
    cacheable_anonymous = _is_cacheable_anonymous_home()
    template_context = {}
    if cacheable_anonymous:
        # 匿名首页没有写操作，避免生成 CSRF Token 时创建 Session Cookie。
        template_context['csrf_token'] = lambda: ''

    response = make_response(render_template('index.html', **template_context))
    if cacheable_anonymous and not session.modified:
        # 浏览器不落盘，Cloudflare 边缘短缓存并在后台刷新。
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Cloudflare-CDN-Cache-Control'] = (
            f'public, max-age={HOME_EDGE_CACHE_SECONDS}, '
            f'stale-while-revalidate={HOME_STALE_WHILE_REVALIDATE_SECONDS}'
        )
        # 已确认请求没有会话 Cookie，清除只读 Session 访问产生的 Vary: Cookie。
        session.accessed = False
    else:
        # 登录态、已有会话或带查询参数的首页必须绕过所有共享缓存。
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['Cloudflare-CDN-Cache-Control'] = 'no-store'
    return response


@bp.route('/status', endpoint='status')
def status():
    """只说明入口与使用边界，不查询个人记录或实时统计。"""
    return render_template('status.html')


@bp.route('/entry', endpoint='role_entry')
def role_entry():
    """角色选择入口"""
    return render_role_entry()


@bp.route('/login', methods=['GET', 'POST'], endpoint='login')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_LOGIN', '5 per 5 minutes'), methods=['POST'], key_func=rate_limit_key)
def login():
    """登录"""
    # URL 不经过 HTML 清理，避免把 & 重复转义为 &amp;。
    raw_next = request.args.get('next') or request.form.get('next')
    next_url = str(raw_next)[:200] if raw_next else None
    return handle_login(next_url)


@bp.route('/register', methods=['GET', 'POST'], endpoint='register')
@limiter.limit(
    lambda: current_app.config.get(
        'RATE_LIMIT_REGISTER_ATTEMPTS',
        '30 per hour',
    ),
    methods=['POST'],
    key_func=registration_rate_limit_key,
)
def register():
    """注册"""
    return handle_register()


@bp.route('/account-link', methods=['GET'], endpoint='account_link')
@login_required
def account_link():
    """网页与微信小程序账号串联的最小页面。"""
    if is_guest_user(current_user):
        return redirect(url_for('public.register'), code=303)
    return render_account_link_page()


@bp.route('/account-link/phone', methods=['POST'], endpoint='account_link_phone')
@login_required
@limiter.limit('10 per hour', key_func=rate_limit_key)
def account_link_phone():
    """保存待验证手机号标识。"""
    if is_guest_user(current_user):
        return redirect(url_for('public.register'), code=303)
    return handle_account_link_phone()


@bp.route('/account-link/code', methods=['POST'], endpoint='account_link_code')
@login_required
@limiter.limit(
    lambda: current_app.config.get('RATE_LIMIT_ACCOUNT_LINK', '5 per hour'),
    key_func=rate_limit_key,
)
def account_link_code():
    """复验当前密码后生成一次性小程序绑定码。"""
    if is_guest_user(current_user):
        return redirect(url_for('public.register'), code=303)
    return handle_account_link_code()


@bp.route('/action', methods=['GET', 'POST'], endpoint='action_check')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_SHORT_CODE', '3 per hour'), methods=['POST'], key_func=rate_limit_key)
def action_check():
    """短码行动确认入口"""
    token = sanitize_input(request.args.get('token'), max_length=200)
    return _handle_action_lookup(token=token)

@bp.route('/action/confirm', methods=['POST'], endpoint='action_confirm')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_CONFIRM', '30 per hour'), key_func=rate_limit_key)
def action_confirm():
    """行动确认"""
    return _handle_action_confirm()


@bp.route('/action/help', methods=['POST'], endpoint='action_help')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_HELP', '10 per hour'), key_func=rate_limit_key)
def action_help():
    """发出求助"""
    return _handle_action_help()


@bp.route('/action/debrief', methods=['POST'], endpoint='action_debrief')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_CONFIRM', '30 per hour'), key_func=rate_limit_key)
def action_debrief():
    """行动复盘"""
    return _handle_action_debrief()


@bp.route('/elder', methods=['GET'], endpoint='elder_entry')
def elder_entry():
    """长者行动入口（短码）"""
    token = sanitize_input(request.args.get('token'), max_length=200)
    return _handle_action_lookup(token=token, entry_action=url_for('public.elder_enter'))


@bp.route('/elder/enter', methods=['POST'], endpoint='elder_enter')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_SHORT_CODE', '3 per hour'), key_func=rate_limit_key)
def elder_enter():
    """长者短码确认"""
    return _handle_action_lookup(entry_action=url_for('public.elder_enter'))


@bp.route('/e/<token>', methods=['GET'], endpoint='elder_token_entry')
def elder_token_entry(token):
    """带令牌的绑定入口"""
    token = sanitize_input(token, max_length=200)
    return _handle_action_lookup(token=token, entry_action=url_for('public.elder_enter'))


@bp.route('/e/<token>/checkin', methods=['POST'], endpoint='elder_token_checkin')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_CONFIRM', '30 per hour'), key_func=rate_limit_key)
def elder_token_checkin(token):
    """带令牌确认"""
    token = sanitize_input(token, max_length=200)
    return _handle_action_confirm(token=token)


@bp.route('/e/<token>/help', methods=['POST'], endpoint='elder_token_help')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_HELP', '10 per hour'), key_func=rate_limit_key)
def elder_token_help(token):
    """带令牌求助"""
    token = sanitize_input(token, max_length=200)
    return _handle_action_help(token=token)


@bp.route('/e/<token>/debrief', methods=['GET', 'POST'], endpoint='elder_token_debrief')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_CONFIRM', '30 per hour'), methods=['POST'], key_func=rate_limit_key)
def elder_token_debrief(token):
    """带令牌复盘"""
    token = sanitize_input(token, max_length=200)
    if request.method == 'POST':
        return _handle_action_debrief(token=token, focus_debrief=True)
    if _formal_web_actions_are_read_only():
        # 正式微信态直接复用固定停用页，避免读取短码、配对和健康行动数据。
        return _handle_action_lookup(
            token=token,
            entry_action=url_for('public.elder_enter'),
        )

    short_code = sanitize_input(request.args.get('short_code'), max_length=12)
    pair = _resolve_pair_from_session_or_code(short_code)
    if not pair or not _validate_pair_token_binding(pair, short_code, token):
        return redirect(url_for('public.elder_token_entry', token=token))

    status_date = today_local()
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, status_date
    )
    action_routes = _resolve_action_routes(token=token)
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
        **action_routes
    )


@bp.route('/transparency', endpoint='transparency')
def transparency():
    """透明度说明"""
    from services.model_validation_service import get_validation_scorecard
    return render_template('transparency.html', validation_scorecard=get_validation_scorecard())


@bp.route('/cooling', endpoint='cooling_resources')
def cooling_resources():
    """避暑资源公开页"""
    # 兼容旧版 location 参数，同时统一交给后端查询，避免地图数据仍混入其他社区。
    community = sanitize_input(
        request.args.get('community') or request.args.get('location'),
        max_length=100,
    )
    resource_type = sanitize_input(
        request.args.get('resource_type') or request.args.get('type'),
        max_length=50
    )
    has_ac_raw = request.args.get('has_ac')
    is_accessible_raw = request.args.get('is_accessible')
    open_only = request.args.get('open_only')
    return render_cooling_resources_page(
        community=community,
        resource_type=resource_type,
        has_ac_raw=has_ac_raw,
        is_accessible_raw=is_accessible_raw,
        open_only=open_only,
        cooling_candidates=_public_cooling_candidates(),
    )


@bp.route('/cooling/<int:resource_id>/feedback', methods=['POST'])
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_CONFIRM', '30 per hour'), key_func=rate_limit_key)
def cooling_feedback(resource_id):
    """网页只接收本站表单中的固定选项，不能由客户端指定照护关系或渠道。"""
    if _formal_web_actions_are_read_only():
        abort(403)
    fields = {'code', 'context', 'csrf_token'}
    if (request.mimetype != 'application/x-www-form-urlencoded' or request.args
            or set(request.form) != fields or any(len(request.form.getlist(k)) != 1 for k in fields)):
        abort(400)
    code = request.form['code']
    context = request.form['context']
    if code not in FEEDBACK_CODES or not context.isascii() or len(context) != 64:
        abort(400)
    actor = resolve_feedback_actor(current_user, session)
    if not actor.ok:
        abort(403)
    owner_id = actor.pair.caregiver_id
    try:
        with owner_write_guard(owner_id):
            # 锁内重读关系、地点和核实时间，防止旧页面把反馈记到其他家庭或新一轮核实。
            actor = resolve_feedback_actor(current_user, session)
            if not actor.ok or actor.pair.caregiver_id != owner_id:
                abort(403)
            resource = CoolingResource.query.filter_by(
                id=resource_id, is_active=True,
            ).populate_existing().with_for_update().first()
            if not resource or compute_verify_status(resource) != 'verified':
                abort(404)
            expected = feedback_context(actor, resource, session['_csrf_token'])
            if not secrets.compare_digest(context, expected):
                abort(403)
            record_feedback(resource, code, pair=actor.pair, channel=actor.channel)
    except OwnerInactiveError:
        abort(403)
    except (SQLAlchemyError, RuntimeError, OSError):
        db.session.rollback()
        flash('暂时没能确认反馈是否记下，请稍后再试。', 'warning')
    else:
        message = '已记下你的接送需求。这里只做记录，不安排接送。' if code == 'need_ride' else (
            f'已记下你的反馈“{FEEDBACK_LABELS[code]}”。'
        )
        flash(message, 'success')
    return redirect(url_for('public.cooling_resources'), code=303)


@bp.route(
    '/duchang-heat-vulnerability-map',
    endpoint='heat_vulnerability_preview',
)
def heat_vulnerability_preview():
    """公开县域热暴露与脆弱性聚合预览，不读取任何个人数据。"""
    summary = _public_heat_preview_summary()
    candidates = _public_cooling_candidates()
    gis_data_url = (
        url_for(
            'public.public_heat_geojson',
            v=PUBLIC_GEOJSON_SHA256[:16],
        )
        if summary.get('available')
        else None
    )

    canonical_url = (
        f'{_trusted_seo_base_url()}/duchang-heat-vulnerability-map'
    )
    cacheable_anonymous = _is_cacheable_anonymous_home()
    template_context = {
        'heat_summary': summary,
        'cooling_candidates': candidates,
        'gis_data_url': gis_data_url,
        'seo_base_url': _trusted_seo_base_url(),
        'seo_canonical_url': canonical_url,
        'seo_robots': 'index, follow',
    }
    if cacheable_anonymous:
        # 匿名公开页无需创建 CSRF Session，便于搜索爬虫稳定抓取。
        template_context['csrf_token'] = lambda: ''

    response = make_response(render_template(
        'heat_vulnerability_preview.html',
        **template_context,
    ))
    response.headers['X-Robots-Tag'] = 'index, follow'
    if cacheable_anonymous and not session.modified:
        response.headers['Cache-Control'] = (
            'public, max-age=900, stale-while-revalidate=300'
        )
        response.headers['Cloudflare-CDN-Cache-Control'] = (
            'public, max-age=900, stale-while-revalidate=300'
        )
        session.accessed = False
    else:
        response.headers['Cache-Control'] = 'private, no-store'
        response.headers['Cloudflare-CDN-Cache-Control'] = 'no-store'
    return response


@bp.route('/risk', endpoint='public_risk')
def public_risk():
    """公开风险与行动建议"""
    location = sanitize_input(request.args.get('location'), max_length=100)
    return render_public_risk_page(location)


@bp.route('/guest', endpoint='guest_login')
@limiter.limit('10 per hour', key_func=rate_limit_key)
def guest_login():
    """游客模式入口"""
    raw_next = request.args.get('next')
    next_url = str(raw_next)[:200] if raw_next else None
    return handle_guest_login(next_url)


@bp.route('/logout', methods=['GET', 'POST'], endpoint='logout')
@login_required
def logout():
    """展示退出确认页，并在用户主动提交后撤销会话。"""
    return handle_logout()


@bp.route('/t/<delivery_token>', methods=['GET', 'POST'], endpoint='track_delivery')
@limiter.limit("30 per minute", key_func=rate_limit_key)
def track_delivery(delivery_token):
    """展示确认页，并仅在用户主动提交后记录首次送达确认。"""
    token = sanitize_input(delivery_token, max_length=80) or ''
    token = token.strip()
    if not token:
        return redirect(url_for('public.index'))

    delivery = AlertDelivery.query.filter_by(delivery_token=token).first()
    if not delivery:
        return redirect(url_for('public.index'))

    checked_at = ensure_utc_aware(utcnow())
    tracking_anchor = _push_tracking_anchor(delivery)
    if tracking_anchor is None:
        return redirect(url_for('public.index'))
    try:
        expires_at = tracking_anchor + timedelta(days=_push_tracking_ttl_days())
    except OverflowError:
        return redirect(url_for('public.index'))
    if checked_at < tracking_anchor or checked_at > expires_at:
        return redirect(url_for('public.index'))

    if request.method in {'GET', 'HEAD'}:
        # GET/HEAD 可能由微信预览、浏览器预取或安全扫描触发，严禁在此写入送达事实。
        response = make_response(
            render_template(
                'push_delivery_confirm.html',
                delivery_token=token,
            )
        )
        response.headers['Cache-Control'] = 'no-store, private, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
        return response

    clicked_at = checked_at

    try:
        # 条件更新让并发或重复提交只产生一次主动确认事实与一次分析事件。
        first_click = (
            AlertDelivery.query.filter(
                AlertDelivery.id == delivery.id,
                AlertDelivery.clicked_at.is_(None),
            ).update(
                {AlertDelivery.clicked_at: clicked_at},
                synchronize_session=False,
            )
            == 1
        )
        if first_click:
            # 主动确认是强送达证据；CAS 不覆盖并发或既有人工复核结论。
            promotable_failed = db.and_(
                AlertDelivery.status == 'failed',
                db.or_(
                    AlertDelivery.error.is_(None),
                    AlertDelivery.error.notin_(tuple(DELIVERY_LOCAL_FAILURES)),
                ),
            )
            db.session.execute(
                db.update(AlertDelivery)
                .where(
                    AlertDelivery.id == delivery.id,
                    AlertDelivery.clicked_at == clicked_at,
                    AlertDelivery.review_action.is_(None),
                    AlertDelivery.reviewed_at.is_(None),
                    db.or_(
                        AlertDelivery.status.in_(('sending', 'uncertain', 'retry_ready')),
                        promotable_failed,
                    ),
                )
                .values(
                    status='sent',
                    error=None,
                    sent_at=db.func.coalesce(AlertDelivery.sent_at, tracking_anchor),
                    reviewed_at=clicked_at,
                    review_action='click_confirmed',
                )
            )
            log_audit(
                'push_delivery_user_confirmed',
                resource_type='alert_delivery',
                resource_id=delivery.id,
                metadata={
                    'previous_status': str(delivery.status or ''),
                    'previous_review_action': delivery.review_action,
                },
            )
            db.session.commit()
            db.session.expire(delivery)
            db.session.refresh(delivery)
            log_usage_event(
                'push_click',
                user_id=delivery.user_id,
                pair_id=delivery.pair_id,
                source='web',
                meta={'alert_id': delivery.alert_id, 'channel': delivery.channel},
            )
        else:
            db.session.rollback()
    except Exception:
        db.session.rollback()
        logger.debug("推送点击记录失败", exc_info=True)

    target = url_for('user.pair_management')
    if current_user.is_authenticated:
        return redirect(target)
    return redirect(url_for('public.login', next=target))


@bp.route('/wxoa', endpoint='wxoa_landing')
def wxoa_landing():
    """WeChat official account landing page (source tracking)."""
    source = sanitize_input(request.args.get('from'), max_length=30) or ''
    article = sanitize_input(request.args.get('article'), max_length=60) or ''
    try:
        log_usage_event(
            'wxoa_land',
            user_id=(current_user.id if current_user.is_authenticated else None),
            source='web',
            meta={'from': source, 'article': article},
        )
    except Exception:
        logger.debug("wxoa_land 埋点写入失败", exc_info=True)
    return render_template('wxoa_landing.html')


@bp.route('/about/trust-network', endpoint='about_trust_network')
def about_trust_network():
    """说明家人转告的使用方法和记录边界。"""
    return render_template('about_trust_network.html')


@bp.route('/account/security', methods=['GET', 'POST'])
@login_required
@limiter.limit('10 per hour', methods=['POST'], key_func=rate_limit_key)
def account_security():
    from flask_login import logout_user
    from core.db_models import User, RecoveryDelegate, FamilyMember
    from services.account_service import (account_write_guard, has_health_consent, reset_password,
        audit, grant_health_consent, withdraw_health, withdraw_member, close_account)
    from services.user.owner_write_guard import OwnerInactiveError
    from services.account_email_service import mail_available, issue_email
    if is_guest_user(current_user):
        return redirect(url_for('public.login'))
    actor_id = int(current_user.id)
    if request.method == 'POST':
        action = request.form.get('action')
        target_name = request.form.get('target_username' if action == 'reset' else 'delegate_username', '').strip()
        target = User.query.filter_by(username=target_name).first() if action in ('reset', 'delegate', 'revoke_delegate') else None
        if action in ('reset', 'delegate', 'revoke_delegate') and target is None:
            flash('无法验证操作者或找回授权', 'error')
            return redirect(url_for('public.account_security'))
        target_id = target.id if target else actor_id
        expected_auth_version = int(current_user.auth_version)
        try:
            with account_write_guard(actor_id, target_id) as owners:
                actor, target = owners[actor_id], owners[target_id]
                if int(actor.auth_version) != expected_auth_version or not actor.check_password(request.form.get('current_password', '')):
                    raise ValueError('当前密码不正确或登录已失效')
                if action == 'verify_email':
                    # 发送器自行提交令牌；owner 锁一直持有至发送完成。
                    if not issue_email(actor, 'verify', locked=True):
                        raise ValueError('邮件通道未启用、邮箱未填写或发送失败；未完成邮箱确认')
                    flash('已提交邮箱确认邮件，实际投递以收到邮件为准', 'info')
                elif action == 'grant_consent':
                    if request.form.get('health_consent') != 'on':
                        raise ValueError('请单独勾选健康信息同意')
                    grant_health_consent(actor, actor)
                elif action == 'withdraw_consent':
                    withdraw_health(actor)
                elif action == 'withdraw_member':
                    member = FamilyMember.query.filter_by(id=request.form.get('member_id', type=int), user_id=actor.id).first()
                    if member is None:
                        abort(404)
                    withdraw_member(member, actor)
                elif action == 'close':
                    if request.form.get('confirm_close') != '注销':
                        raise ValueError('请输入“注销”确认')
                    close_account(actor)
                    logout_user()
                    session.clear()
                    flash('账号已注销，个人资料已清理', 'success')
                    return redirect(url_for('public.index'))
                elif action in ('delegate', 'revoke_delegate'):
                    if target.id == actor.id or target.role not in ('user', 'caregiver'):
                        raise ValueError('请提供有效的家属账号')
                    row = RecoveryDelegate.query.filter_by(user_id=actor.id, delegate_id=target.id).first()
                    if action == 'delegate':
                        if row is None:
                            row = RecoveryDelegate(user_id=actor.id, delegate_id=target.id, verified_at=utcnow())
                            db.session.add(row)
                        row.verified_at, row.revoked_at = utcnow(), None
                    elif row:
                        row.revoked_at = utcnow()
                    audit(actor, action, actor)
                elif action == 'reset':
                    if request.form.get('new_password') != request.form.get('confirm_password'):
                        raise ValueError('两次新密码不一致')
                    reset_password(actor, target, request.form.get('current_password', ''), request.form.get('new_password', ''))
                else:
                    abort(400)
                db.session.commit()
                flash('设置已保存', 'success')
        except (ValueError, OwnerInactiveError) as exc:
            db.session.rollback()
            flash(str(exc), 'error')
        return redirect(url_for('public.account_security'))
    delegates = db.session.query(User.username).join(RecoveryDelegate, RecoveryDelegate.delegate_id == User.id).filter(
        RecoveryDelegate.user_id == actor_id, RecoveryDelegate.revoked_at.is_(None)).all()
    members = FamilyMember.query.filter_by(user_id=actor_id).all()
    return render_template('account_security.html', delegates=delegates, members=members, mail_available=mail_available(), health_consent_current=has_health_consent(current_user))


@bp.route('/forgot-password', methods=['GET', 'POST'])
@limiter.limit('5 per hour', methods=['POST'], key_func=rate_limit_key)
def forgot_password():
    from core.db_models import User
    from services.account_email_service import mail_available, issue_email
    available = mail_available()
    if request.method == 'POST' and available:
        email = (request.form.get('email') or '').strip().lower()[:120]
        user = User.query.filter(db.func.lower(User.email) == email).first() if email else None
        issue_email(user, 'reset')
        # 不区分不存在、未验证、停用或发送失败，避免泄露注册信息。
        flash('如果该邮箱关联有效且已验证的账号，系统会尝试发送找回邮件。请检查收件箱；没有收到可联系已授权家属。', 'info')
    return render_template('forgot_password.html', mail_available=available)


@bp.route('/privacy')
def privacy():
    return render_template('privacy.html')


@bp.route('/account/email-token', methods=['GET', 'POST'])
@limiter.limit('10 per hour', methods=['POST'], key_func=rate_limit_key)
def account_email_token():
    from services.account_email_service import consume_email
    purpose = request.form.get('purpose') if request.method == 'POST' else request.args.get('purpose')
    if purpose not in ('verify', 'reset'):
        abort(400)
    error = None
    if request.method == 'POST':
        try:
            if purpose == 'reset' and request.form.get('new_password') != request.form.get('confirm_password'):
                raise ValueError('两次新密码不一致')
            consume_email(request.form.get('token'), purpose, request.form.get('new_password'))
            flash('邮箱已验证' if purpose == 'verify' else '密码已重置，请重新登录', 'success')
            return redirect(url_for('public.login'))
        except ValueError as exc:
            db.session.rollback()
            error = str(exc)
    response = make_response(render_template('account_email_token.html', purpose=purpose, error=error))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response
