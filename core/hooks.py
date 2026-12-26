# -*- coding: utf-8 -*-
"""Request/response hooks and template helpers."""
import hashlib
import json
import logging
import os
import secrets
import time
from datetime import datetime
from pathlib import Path
from stat import S_ISREG

from flask import g, jsonify, request
from flask_login import current_user
from jinja2.utils import LRUCache

from core.metric_explanations import (
    get_metric_explanation_groups,
    get_metric_explanations,
)
from core.security import csrf_failure_response, generate_csrf_token, validate_csrf
from core.weather import (
    get_location_options,
    get_user_location_value,
    normalize_location_name
)
from utils.parsers import safe_json_loads

logger = logging.getLogger(__name__)

MAX_JSON_BYTES = 10 * 1024
MAX_JSON_DEPTH = 5
_INVALID_TEMPLATE_JSON = object()
# Windows 的 ctime 可能记录创建时间，恢复 mtime 后需要重读内容才能确认版本。
_HAS_STAT_CHANGE_TIME = os.name == 'posix'


def _redact_sensitive_path(path):
    """结构化日志不得记录行动链接或点击追踪 token。"""
    path = str(path or '')
    for prefix in ('/e/', '/t/'):
        if not path.startswith(prefix):
            continue
        remainder = path[len(prefix):]
        suffix = ''
        if '/' in remainder:
            _, tail = remainder.split('/', 1)
            suffix = f'/{tail}'
        return f'{prefix}<token>{suffix}'
    return path


def _exceeds_json_depth(value, max_depth, current_depth=1):
    if current_depth > max_depth:
        return True
    if isinstance(value, dict):
        for item in value.values():
            if _exceeds_json_depth(item, max_depth, current_depth + 1):
                return True
    elif isinstance(value, list):
        for item in value:
            if _exceeds_json_depth(item, max_depth, current_depth + 1):
                return True
    return False


def _valid_key_length(value):
    return isinstance(value, str) and 20 <= len(value) <= 100


def _asset_revision(info):
    # 文件替换、原位改写或在发布时恢复修改时间，都要重新核对内容。
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _static_asset_version(root, filename, versions):
    relative = Path(filename)
    if relative.anchor or not relative.name or '..' in relative.parts:
        return None
    # 静态目录由部署维护；请求只能为其中未经符号链接跳转的文件生成版本。
    base = Path(root)
    candidate = base / relative
    path = candidate.resolve(strict=True)
    if path != candidate:
        # 部署根本身可以是发布链接；一般的绝对目录只需解析一次。
        base = base.resolve(strict=True)
        candidate = base / relative
    if path != candidate or not path.is_relative_to(base):
        return None
    info = path.stat()
    if not S_ISREG(info.st_mode):
        return None
    if path.suffix.lower() not in ('.css', '.js'):
        return int(info.st_mtime)

    revision = _asset_revision(info)
    cached = versions.get(revision) if _HAS_STAT_CHANGE_TIME else None
    if cached is not None:
        return cached
    with path.open('rb') as asset:
        if _asset_revision(os.fstat(asset.fileno())) != revision:
            return None
        version = hashlib.file_digest(asset, 'sha256').hexdigest()[:12]
        # 校验读取期间的版本，避免缓存发布时写到一半的文件。
        if _asset_revision(os.fstat(asset.fileno())) != revision:
            return None
    if _HAS_STAT_CHANGE_TIME:
        versions[revision] = version
    return version


def register_hooks(app):
    """Register app hooks, filters, and context processors."""
    @app.errorhandler(413)
    def request_too_large(_error):
        return jsonify({'success': False, 'error': 'request_too_large'}), 413

    @app.before_request
    def enforce_request_body_limit():
        # 先检查长度，CSRF 或业务代码不得先解析超大请求体。
        maximum = app.config.get('MAX_CONTENT_LENGTH', 1024 * 1024)
        if request.content_length is not None and request.content_length > maximum:
            from werkzeug.exceptions import RequestEntityTooLarge
            raise RequestEntityTooLarge()
        if request.environ.get('wsgi.input_terminated') and not request.environ.get('CONTENT_LENGTH'):
            # 分块上传无 Content-Length，额外读取一个哨兵字节区分恰好上限与超限。
            import io
            from werkzeug.exceptions import RequestEntityTooLarge
            body = request.environ['wsgi.input'].read(maximum + 1)
            if len(body) > maximum:
                raise RequestEntityTooLarge()
            request.environ['wsgi.input'] = io.BytesIO(body)
            request.environ['CONTENT_LENGTH'] = str(len(body))

    @app.before_request
    def init_request_context():
        """初始化请求上下文（结构化日志使用）"""
        g.request_id = request.headers.get('X-Request-Id') or secrets.token_hex(8)
        g.request_start = time.perf_counter()
        g.external_api_timings = []

    @app.before_request
    def csrf_protect():
        """统一CSRF校验"""
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            # MiniProgram API uses Bearer token auth and must not require CSRF.
            if request.path.startswith('/mp/api/'):
                return None
            if not validate_csrf():
                return csrf_failure_response()

    @app.after_request
    def log_request(response):
        """结构化请求日志"""
        if not app.config.get('FEATURE_STRUCTURED_LOGS'):
            return response
        try:
            duration_ms = None
            if hasattr(g, 'request_start'):
                duration_ms = round((time.perf_counter() - g.request_start) * 1000, 2)
            user_id = None
            user_role = None
            if current_user.is_authenticated:
                user_id = getattr(current_user, 'id', None)
                user_role = getattr(current_user, 'role', None)
            log_payload = {
                'request_id': getattr(g, 'request_id', None),
                'user_id': user_id,
                'user_role': user_role,
                'method': request.method,
                'path': _redact_sensitive_path(request.path),
                'endpoint': request.endpoint,
                'status': response.status_code,
                'duration_ms': duration_ms,
                'external_api': getattr(g, 'external_api_timings', [])
            }
            logger.info(json.dumps(log_payload, ensure_ascii=False))
            if getattr(g, 'request_id', None):
                response.headers['X-Request-Id'] = g.request_id
        except Exception as exc:
            logger.debug("结构化日志失败: %s", exc)
        return response

    @app.template_filter('from_json')
    def from_json_filter(value):
        """将JSON字符串转换为Python对象"""
        if not value:
            return []
        try:
            raw = value if isinstance(value, (str, bytes, bytearray)) else str(value)
            size = len(raw.encode('utf-8')) if isinstance(raw, str) else len(raw)
        except (TypeError, ValueError, RecursionError):
            logger.warning("模板 JSON 编码无效")
            return []
        if size > MAX_JSON_BYTES:
            logger.warning("模板 JSON 超过字节上限")
            return []
        # 单独标记解析失败，保留合法的 null、空对象和空数组。
        parsed = safe_json_loads(raw, _INVALID_TEMPLATE_JSON)
        if parsed is _INVALID_TEMPLATE_JSON:
            logger.warning("模板 JSON 解析失败")
            return []
        if _exceeds_json_depth(parsed, MAX_JSON_DEPTH):
            logger.warning("模板 JSON 超过深度上限")
            return []
        return parsed

    static_versions = LRUCache(256)

    @app.url_defaults
    def add_static_version(endpoint, values):
        """让 Python 与模板生成的站内静态链接共用同一版本。"""
        if endpoint != 'static' or 'v' in values or not app.static_folder:
            return
        filename = values.get('filename')
        if not isinstance(filename, (str, os.PathLike)):
            return
        try:
            version = _static_asset_version(app.static_folder, filename, static_versions)
        except (OSError, ValueError, RuntimeError):
            # 可选资源缺失或无法读取时保留 Flask 生成的原链接。
            return
        if version is not None:
            values['v'] = version

    @app.context_processor
    def inject_now():
        """注入当前时间到模板"""
        current_location = normalize_location_name(get_user_location_value())
        payload = {
            'now': lambda: datetime.now(tz=__import__('zoneinfo').ZoneInfo('Asia/Shanghai')),
            'csrf_token': generate_csrf_token,
            'current_location': current_location,
            'location_options': get_location_options(),
            'ai_models': app.config.get('AI_ALLOWED_MODELS', []),
            'metric_explanations': get_metric_explanations(),
            'metric_explanation_groups': get_metric_explanation_groups(),
            'feature_flags': {
                'explain_output': app.config.get('FEATURE_EXPLAIN_OUTPUT'),
                'emergency_triage': app.config.get('FEATURE_EMERGENCY_TRIAGE'),
                'elder_mode': app.config.get('FEATURE_ELDER_MODE'),
                'notifications': app.config.get('FEATURE_NOTIFICATIONS'),
                'heat_exposure_gis': app.config.get('FEATURE_HEAT_EXPOSURE_GIS')
            }
        }
        map_endpoints = {'user.community_risk', 'public.cooling_resources'}
        map_paths = {'/community-risk', '/cooling'}
        needs_map_keys = request.endpoint in map_endpoints or request.path in map_paths
        if needs_map_keys:
            amap_key = app.config.get('AMAP_JS_API_KEY', '')
            amap_code = app.config.get('AMAP_SECURITY_JS_CODE', '')
            if _valid_key_length(amap_key):
                payload['amap_key'] = amap_key
            elif amap_key:
                logger.warning("Invalid AMAP_JS_API_KEY length; skipping template injection")
            if _valid_key_length(amap_code):
                payload['amap_security_js_code'] = amap_code
            elif amap_code:
                logger.warning("Invalid AMAP_SECURITY_JS_CODE length; skipping template injection")
        return payload

    app.jinja_env.globals['csrf_token'] = generate_csrf_token

    static_max_age = app.config.get('STATIC_CACHE_MAX_AGE_SECONDS', 0)
    try:
        static_max_age = int(static_max_age) if static_max_age is not None else 0
    except (TypeError, ValueError):
        static_max_age = 0

    if static_max_age > 0:
        def _get_send_file_max_age(filename):  # noqa: ANN001 - Flask hook signature
            # Apply only to Flask's built-in /static endpoint.
            if (request.path or '').startswith('/static/'):
                return static_max_age
            return None
        # Instance override (Flask uses this hook when serving static and send_file).
        app.get_send_file_max_age = _get_send_file_max_age
