# -*- coding: utf-8 -*-
"""Application configuration loader."""
import os
import secrets
from pathlib import Path

from config import (
    AI_ALLOWED_MODELS,
    CITY_LOCATION_MAP,
    COMMUNITY_COORDS_GCJ,
    DEFAULT_CITY,
    DEFAULT_LOCATION,
    WEAK_SECRET_KEYWORDS,
)
from core.constants import DEFAULT_CITY_LABEL, WEATHER_CACHE_TTL_MINUTES
from utils.parsers import parse_bool, parse_float, parse_int

QWEATHER_API_BASE_DEFAULT = ''
SILICONFLOW_API_BASE_DEFAULT = 'https://api.siliconflow.cn/v1'
WXPUSHER_API_BASE_DEFAULT = 'https://wxpusher.zjiecode.com/api'


def _contains_weak_keyword(value):
    if not value:
        return False
    lowered = value.lower()
    return any(keyword in lowered for keyword in WEAK_SECRET_KEYWORDS)


def _is_memory_storage_uri(uri):
    if not isinstance(uri, str):
        return False
    return uri.strip().lower().startswith('memory://')


def resolve_database_uri():
    """Resolve database URI from env or local storage."""
    env_uri = (os.getenv('DATABASE_URI') or '').strip()
    repo_root = Path(__file__).resolve().parents[1]
    storage_db = repo_root / 'storage' / 'health_weather.db'
    instance_db = repo_root / 'instance' / 'health_weather.db'

    if env_uri:
        return _normalize_sqlite_uri(env_uri, repo_root)
    if storage_db.exists():
        return f"sqlite:///{storage_db.as_posix()}"
    if instance_db.exists():
        return f"sqlite:///{instance_db.as_posix()}"
    return 'sqlite:///health_weather.db'


def _normalize_sqlite_uri(database_uri, repo_root):
    """Normalize sqlite URIs to avoid Flask-SQLAlchemy "double instance/" paths.

    Flask-SQLAlchemy treats relative sqlite paths as relative to app.instance_path.
    Many configs use DATABASE_URI=sqlite:///instance/xxx.db expecting repo-root-relative,
    which becomes instance/instance/xxx.db at runtime and fails to open.

    We interpret sqlite paths that include subdirectories as repo-root-relative and
    convert them to absolute paths to keep behavior consistent and predictable.
    """
    if not isinstance(database_uri, str):
        return database_uri
    uri = database_uri.strip()
    if not uri:
        return uri

    # Handle common sqlite drivernames; keep any query string intact.
    for scheme in ('sqlite:///', 'sqlite+pysqlite:///'):
        if not uri.startswith(scheme):
            continue
        path_and_query = uri[len(scheme):]
        path_part, sep, query = path_and_query.partition('?')
        if not path_part or path_part == ':memory:':
            return uri
        if path_part.startswith('/'):
            return uri

        # If the path contains a directory, make it absolute relative to repo_root to
        # avoid being re-rooted under Flask's instance_path.
        if '/' in path_part or '\\' in path_part:
            abs_path = (repo_root / path_part).resolve()
            normalized = f"{scheme}{abs_path.as_posix()}"
            if sep:
                normalized += f"?{query}"
            return normalized
        return uri

    return uri


def resolve_sqlite_db_path(database_uri, repo_root=None, instance_dir=None):
    """将 sqlite URI 解析为稳定的本地路径。"""
    if repo_root is None:
        repo_root = Path(__file__).resolve().parents[1]
    repo_root = Path(repo_root)
    if instance_dir is None:
        instance_dir = repo_root / 'instance'
    instance_dir = Path(instance_dir)
    normalized_uri = _normalize_sqlite_uri(database_uri, repo_root)
    if not isinstance(normalized_uri, str):
        return None

    for scheme in ('sqlite:///', 'sqlite+pysqlite:///'):
        if not normalized_uri.startswith(scheme):
            continue
        path_and_query = normalized_uri[len(scheme):]
        path_part, _, _query = path_and_query.partition('?')
        if not path_part or path_part == ':memory:':
            return None
        if path_part.startswith('/'):
            return Path(path_part)
        # Flask-SQLAlchemy 会把 sqlite 相对路径放到 instance_path 下。
        return (instance_dir / path_part).resolve()

    return None


def resolve_engine_options(database_uri):
    if database_uri.startswith('sqlite'):
        return {}
    return {
        'pool_pre_ping': True,
        'pool_size': 10,
        'max_overflow': 20,
        'pool_recycle': 3600
    }


def validate_production_config():
    """验证生产环境必需的配置项。

    生产环境缺少必需配置时会抛出 RuntimeError。
    """
    errors = []
    debug_value = parse_bool(os.getenv('DEBUG'), default=False)
    secret_key_env = (os.getenv('SECRET_KEY') or '').strip()
    pair_token_pepper = (os.getenv('PAIR_TOKEN_PEPPER') or '').strip()
    rate_limit_storage_env = (os.getenv('RATE_LIMIT_STORAGE_URI') or '').strip()
    redis_url = (os.getenv('REDIS_URL') or '').strip()

    if not debug_value:
        if not secret_key_env:
            raise RuntimeError(
                "SECRET_KEY 未设置！生产环境必须配置。\n"
                "  生成方式: python3 -c 'import secrets; print(secrets.token_hex(32))'"
            )
        if len(secret_key_env) < 32:
            raise RuntimeError("SECRET_KEY 长度过短，生产环境必须 >= 32 位。")
        if _contains_weak_keyword(secret_key_env):
            raise RuntimeError("SECRET_KEY 包含弱关键词（dev/test/secret 等），请更换随机密钥。")
        if secret_key_env in ('your-secret-key-here', 'your-secret-key-change-in-production', 'change-me-min-32-chars'):
            raise RuntimeError("SECRET_KEY 使用了示例值，必须替换为真实的随机密钥！")

        if not pair_token_pepper:
            raise RuntimeError(
                "PAIR_TOKEN_PEPPER 未设置！生产环境必须配置。\n"
                "  生成方式: python3 -c 'import secrets; print(secrets.token_hex(32))'"
            )
        if pair_token_pepper in ('your-pair-token-pepper-here', 'change-me-min-32-chars'):
            raise RuntimeError("PAIR_TOKEN_PEPPER 使用了示例值，必须替换为真实的随机密钥！")

        effective_rate_limit_uri = rate_limit_storage_env or redis_url or 'memory://'
        if _is_memory_storage_uri(effective_rate_limit_uri):
            raise RuntimeError(
                "生产环境禁止使用 memory:// 作为限流存储，请配置 REDIS_URL 或 RATE_LIMIT_STORAGE_URI。"
            )

    database_uri = resolve_database_uri()
    db_path = resolve_sqlite_db_path(database_uri, Path(__file__).resolve().parents[1])
    if db_path is not None:
        db_dir = db_path.parent
        if not db_dir.exists():
            try:
                db_dir.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                errors.append(f"无法创建数据库目录 {db_dir}: {exc}")

    if errors:
        raise RuntimeError(
            "配置验证失败，无法启动应用：\n" +
            "\n".join(f"  - {err}" for err in errors) +
            "\n\n请参考 .env.example 文件配置环境变量。"
        )


def _configure_sentry(app, logger):
    dsn = app.config.get('SENTRY_DSN')
    if not dsn:
        return
    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration
    except ImportError:
        logger.warning("SENTRY_DSN 已配置但 sentry-sdk 未安装，已跳过初始化。")
        return

    try:
        sentry_sdk.init(
            dsn=dsn,
            integrations=[FlaskIntegration()],
            traces_sample_rate=app.config.get('SENTRY_TRACES_SAMPLE_RATE', 0.0),
            environment=app.config.get('SENTRY_ENVIRONMENT') or None,
            release=app.config.get('SENTRY_RELEASE') or None,
            send_default_pii=app.config.get('SENTRY_SEND_PII', False)
        )
        logger.info("Sentry 已初始化")
    except Exception as exc:
        logger.warning("Sentry 初始化失败: %s", exc)


def _normalized_env_value(key, default=None):
    value = os.getenv(key)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def configure_app(app, logger):
    """Load configuration into the Flask app."""
    secret_key_is_generated = False

    debug_value = parse_bool(os.getenv('DEBUG'), default=False)
    secret_key_env = _normalized_env_value('SECRET_KEY')
    qweather_key = _normalized_env_value('QWEATHER_KEY', '')
    qweather_api_base = _normalized_env_value('QWEATHER_API_BASE', QWEATHER_API_BASE_DEFAULT)
    qweather_auth_mode = _normalized_env_value('QWEATHER_AUTH_MODE', '').lower()
    if not qweather_auth_mode:
        qweather_auth_mode = 'api_key' if qweather_key else 'disabled'
    if qweather_auth_mode not in {'api_key', 'jwt', 'disabled'}:
        raise RuntimeError("QWEATHER_AUTH_MODE 必须是 api_key、jwt 或 disabled。")
    qweather_jwt_kid = _normalized_env_value('QWEATHER_JWT_KID', '')
    qweather_jwt_project_id = _normalized_env_value('QWEATHER_JWT_PROJECT_ID', '')
    qweather_jwt_private_key_path = _normalized_env_value('QWEATHER_JWT_PRIVATE_KEY_PATH', '')
    amap_js_key = _normalized_env_value('AMAP_JS_API_KEY', '')
    amap_service_key = _normalized_env_value('AMAP_WEB_SERVICE_KEY', '')
    if amap_js_key and amap_service_key and amap_js_key == amap_service_key:
        raise RuntimeError('AMAP_JS_API_KEY 与 AMAP_WEB_SERVICE_KEY 必须使用不同用途的密钥。')
    amap_security_js_code = _normalized_env_value('AMAP_SECURITY_JS_CODE', '')
    siliconflow_key = _normalized_env_value('SILICONFLOW_API_KEY', '')
    siliconflow_base = _normalized_env_value('SILICONFLOW_API_BASE', SILICONFLOW_API_BASE_DEFAULT)
    wxpusher_app_token = _normalized_env_value('WXPUSHER_APP_TOKEN', '')
    wxpusher_api_base = _normalized_env_value('WXPUSHER_API_BASE', WXPUSHER_API_BASE_DEFAULT)
    public_base_url = _normalized_env_value('PUBLIC_BASE_URL', '')
    pair_token_pepper = _normalized_env_value('PAIR_TOKEN_PEPPER', '')
    demo_mode = os.getenv('DEMO_MODE')
    default_city = _normalized_env_value('DEFAULT_CITY', DEFAULT_CITY)
    default_location = _normalized_env_value('DEFAULT_LOCATION', DEFAULT_LOCATION)
    qweather_canonical_location = _normalized_env_value(
        'QWEATHER_CANONICAL_LOCATION',
        default_location,
    )
    redis_url = _normalized_env_value('REDIS_URL', '')
    weather_cache_redis_url = _normalized_env_value('WEATHER_CACHE_REDIS_URL', redis_url)

    validate_production_config()

    database_uri = resolve_database_uri()
    app.config['SQLALCHEMY_DATABASE_URI'] = database_uri
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = resolve_engine_options(database_uri)

    app.config['DEBUG'] = bool(debug_value)

    secret_key = secret_key_env
    if not secret_key:
        secret_key = secrets.token_urlsafe(32)
        secret_key_is_generated = True
        logger.warning("SECRET_KEY 未配置，已使用临时随机值；生产环境请设置 SECRET_KEY。")

    app.config['SECRET_KEY'] = secret_key
    # 请求体限制由 Werkzeug 在读取流时执行，覆盖 JSON 和表单。
    for name, default in {
        'MAX_CONTENT_LENGTH': 1024 * 1024,
        'REGISTER_MAX_CONTENT_LENGTH': 8 * 1024,
        'EVENT_META_MAX_BYTES': 2048, 'EVENT_META_MAX_DEPTH': 5, 'EVENT_META_MAX_FIELDS': 64,
        'PAIR_MAX_PER_USER': 20, 'PAIR_LIST_PAGE_SIZE': 20,
        'AI_USER_DAILY_LIMIT': 60, 'AI_DAILY_LIMIT': 300, 'AI_MONTHLY_LIMIT': 5000,
        'AI_USER_DAILY_TOKEN_LIMIT': 200000, 'AI_DAILY_TOKEN_LIMIT': 1200000,
        'AI_MONTHLY_TOKEN_LIMIT': 20000000,
        'GEOCODE_USER_DAILY_LIMIT': 20, 'GEOCODE_DAILY_LIMIT': 200, 'GEOCODE_MONTHLY_LIMIT': 3000,
        'LOCATION_CACHE_MAX_ROWS': 1000, 'GEOCODE_RESPONSE_MAX_BYTES': 65536,
    }.items():
        app.config[name] = max(0, parse_int(os.getenv(name, str(default)), default=default))
    app.config['QWEATHER_KEY'] = qweather_key
    app.config['QWEATHER_API_BASE'] = qweather_api_base
    app.config['QWEATHER_AUTH_MODE'] = qweather_auth_mode
    app.config['QWEATHER_JWT_KID'] = qweather_jwt_kid
    app.config['QWEATHER_JWT_PROJECT_ID'] = qweather_jwt_project_id
    app.config['QWEATHER_JWT_PRIVATE_KEY_PATH'] = qweather_jwt_private_key_path
    app.config['QWEATHER_CANONICAL_LOCATION'] = qweather_canonical_location
    app.config['AMAP_JS_API_KEY'] = amap_js_key
    app.config['AMAP_WEB_SERVICE_KEY'] = amap_service_key
    # 旧密钥用途不明，不能自动注入浏览器或当作服务端密钥。
    app.config['AMAP_KEY'] = ''
    app.config['AMAP_SECURITY_JS_CODE'] = amap_security_js_code
    app.config['SILICONFLOW_API_KEY'] = siliconflow_key
    app.config['SILICONFLOW_API_BASE'] = siliconflow_base
    app.config['WXPUSHER_APP_TOKEN'] = wxpusher_app_token
    app.config['WXPUSHER_API_BASE'] = wxpusher_api_base
    app.config['PUBLIC_BASE_URL'] = public_base_url
    app.config['PREFERRED_URL_SCHEME'] = 'https' if not app.config['DEBUG'] else 'http'
    app.config['SESSION_COOKIE_SECURE'] = not app.config['DEBUG']
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['REMEMBER_COOKIE_SECURE'] = not app.config['DEBUG']
    app.config['REMEMBER_COOKIE_HTTPONLY'] = True
    app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
    app.config['AI_ALLOWED_MODELS'] = AI_ALLOWED_MODELS
    app.config['DEFAULT_CITY'] = default_city or DEFAULT_CITY_LABEL
    app.config['DEFAULT_LOCATION'] = default_location or DEFAULT_LOCATION
    app.config['CITY_LOCATION_MAP'] = CITY_LOCATION_MAP
    app.config['COMMUNITY_COORDS_GCJ'] = COMMUNITY_COORDS_GCJ
    app.config.setdefault('AI_CONNECT_TIMEOUT', parse_float(os.getenv('AI_CONNECT_TIMEOUT', '8'), default=8.0))
    app.config.setdefault('AI_READ_TIMEOUT', parse_float(os.getenv('AI_READ_TIMEOUT', '60'), default=60.0))
    app.config.setdefault('AI_REQUEST_RETRIES', parse_int(os.getenv('AI_REQUEST_RETRIES', '1'), default=1))
    app.config.setdefault('AI_MAX_TOKENS', parse_int(os.getenv('AI_MAX_TOKENS', '800'), default=800))
    app.config.setdefault('DEMO_MODE', parse_bool(demo_mode, default=False))
    app.config.setdefault('FEATURE_API_V1', parse_bool(os.getenv('FEATURE_API_V1', '1'), default=True))
    app.config.setdefault('FEATURE_EXPLAIN_OUTPUT', parse_bool(os.getenv('FEATURE_EXPLAIN_OUTPUT', '0'), default=False))
    app.config.setdefault('FEATURE_EMERGENCY_TRIAGE', parse_bool(os.getenv('FEATURE_EMERGENCY_TRIAGE', '0'), default=False))
    app.config.setdefault('FEATURE_ELDER_MODE', parse_bool(os.getenv('FEATURE_ELDER_MODE', '0'), default=False))
    app.config.setdefault('FEATURE_NOTIFICATIONS', parse_bool(os.getenv('FEATURE_NOTIFICATIONS', '0'), default=False))
    app.config.setdefault('FEATURE_HEAT_EXPOSURE_GIS', parse_bool(os.getenv('FEATURE_HEAT_EXPOSURE_GIS', '0'), default=False))
    # 热暴露 GIS 界面版本：workbench 为医生工作台，legacy 为 v1.2 科研展示版（回滚开关）。
    app.config.setdefault('HEAT_EXPOSURE_GIS_UI', os.getenv('HEAT_EXPOSURE_GIS_UI', 'workbench').strip().lower() or 'workbench')
    # 天地图浏览器端 key；为空时工作台退回高德瓦片并自动做 GCJ-02 纠偏。
    app.config.setdefault('TIANDITU_TK', os.getenv('TIANDITU_TK', '').strip())
    app.config.setdefault('FEATURE_AUDIT_LOGS', parse_bool(os.getenv('FEATURE_AUDIT_LOGS', '0'), default=False))
    app.config.setdefault('FEATURE_STRUCTURED_LOGS', parse_bool(os.getenv('FEATURE_STRUCTURED_LOGS', '1'), default=True))
    app.config.setdefault('TRUSTED_PROXY_CIDRS', os.getenv('TRUSTED_PROXY_CIDRS', '127.0.0.1/32,::1/128'))
    app.config.setdefault(
        'FORECAST_CACHE_TTL_MINUTES',
        max(parse_int(os.getenv('FORECAST_CACHE_TTL_MINUTES', '30'), default=30), 10)
    )
    app.config.setdefault(
        'WEATHER_CACHE_TTL_MINUTES',
        max(
            parse_int(
                os.getenv('WEATHER_CACHE_TTL_MINUTES', str(WEATHER_CACHE_TTL_MINUTES)),
                default=WEATHER_CACHE_TTL_MINUTES,
            ),
            10,
        )
    )
    app.config.setdefault(
        'QWEATHER_WARNING_CACHE_TTL_MINUTES',
        max(parse_int(os.getenv('QWEATHER_WARNING_CACHE_TTL_MINUTES', '30'), default=30), 10)
    )
    app.config.setdefault(
        'QWEATHER_MONTHLY_REQUEST_LIMIT',
        max(parse_int(os.getenv('QWEATHER_MONTHLY_REQUEST_LIMIT', '40000'), default=40000), 0)
    )
    app.config.setdefault(
        'QWEATHER_BUDGET_FAIL_CLOSED',
        parse_bool(os.getenv('QWEATHER_BUDGET_FAIL_CLOSED', '1'), default=True)
    )
    if qweather_auth_mode != 'disabled' and not qweather_api_base:
        logger.warning("QWEATHER_API_BASE 未配置，将跳过 QWeather Host 相关调用并使用兜底链路。")
    if qweather_auth_mode == 'api_key' and not qweather_key:
        logger.warning("QWEATHER_AUTH_MODE=api_key 但 QWEATHER_KEY 未配置，QWeather 不会生效。")
    if qweather_auth_mode == 'jwt':
        missing_jwt_fields = [
            name
            for name, value in (
                ('QWEATHER_JWT_KID', qweather_jwt_kid),
                ('QWEATHER_JWT_PROJECT_ID', qweather_jwt_project_id),
                ('QWEATHER_JWT_PRIVATE_KEY_PATH', qweather_jwt_private_key_path),
            )
            if not value
        ]
        if missing_jwt_fields:
            logger.warning("QWeather JWT 配置不完整，缺少: %s", ', '.join(missing_jwt_fields))
    app.config.setdefault('NOTIFICATION_ESCALATION_DAYS', parse_int(os.getenv('NOTIFICATION_ESCALATION_DAYS', '3'), default=3))
    app.config.setdefault('NOTIFICATION_MAX_DAILY', parse_int(os.getenv('NOTIFICATION_MAX_DAILY', '5'), default=5))
    app.config.setdefault('HEAT_HOT_DAY_THRESHOLD', parse_float(os.getenv('HEAT_HOT_DAY_THRESHOLD', '35'), default=35.0))
    app.config.setdefault('RATE_LIMITS', os.getenv('RATE_LIMITS', '200 per minute'))

    rate_limit_storage_env = _normalized_env_value('RATE_LIMIT_STORAGE_URI')
    if rate_limit_storage_env:
        rate_limit_storage_default = rate_limit_storage_env
    elif redis_url:
        rate_limit_storage_default = redis_url
    else:
        rate_limit_storage_default = 'memory://'
    app.config.setdefault('RATE_LIMIT_STORAGE_URI', rate_limit_storage_default)
    app.config.setdefault('REDIS_URL', redis_url)
    app.config.setdefault('WEATHER_CACHE_REDIS_URL', weather_cache_redis_url)

    app.config.setdefault('RATE_LIMIT_WEATHER', os.getenv('RATE_LIMIT_WEATHER', app.config['RATE_LIMITS']))
    app.config.setdefault('RATE_LIMIT_FORECAST', os.getenv('RATE_LIMIT_FORECAST', app.config['RATE_LIMITS']))
    app.config.setdefault('RATE_LIMIT_CHRONIC', os.getenv('RATE_LIMIT_CHRONIC', app.config['RATE_LIMITS']))
    app.config.setdefault('RATE_LIMIT_ML', os.getenv('RATE_LIMIT_ML', app.config['RATE_LIMITS']))
    app.config.setdefault('RATE_LIMIT_AI', os.getenv('RATE_LIMIT_AI', '30 per hour'))
    app.config.setdefault('RATE_LIMIT_LOGIN', os.getenv('RATE_LIMIT_LOGIN', '5 per 5 minutes'))
    app.config.setdefault('LOGIN_MAX_FAILURES', parse_int(os.getenv('LOGIN_MAX_FAILURES', '5'), default=5))
    app.config.setdefault('LOGIN_LOCKOUT_SECONDS', parse_int(os.getenv('LOGIN_LOCKOUT_SECONDS', '300'), default=300))
    app.config.setdefault('RATE_LIMIT_SHORT_CODE', os.getenv('RATE_LIMIT_SHORT_CODE', '3 per hour'))
    app.config.setdefault('RATE_LIMIT_CONFIRM', os.getenv('RATE_LIMIT_CONFIRM', '30 per hour'))
    app.config.setdefault('RATE_LIMIT_HELP', os.getenv('RATE_LIMIT_HELP', '10 per hour'))
    app.config.setdefault('RATE_LIMIT_ESCALATE', os.getenv('RATE_LIMIT_ESCALATE', '10 per hour'))
    app.config.setdefault('RATE_LIMIT_AMAP_PROXY', os.getenv('RATE_LIMIT_AMAP_PROXY', '30 per minute'))
    app.config.setdefault('RATE_LIMIT_MP_READ', os.getenv('RATE_LIMIT_MP_READ', '120 per minute'))
    app.config.setdefault('RATE_LIMIT_MP_WRITE', os.getenv('RATE_LIMIT_MP_WRITE', '30 per minute'))
    app.config.setdefault('RATE_LIMIT_MP_ALERTS', os.getenv('RATE_LIMIT_MP_ALERTS', '30 per minute'))
    app.config.setdefault('RATE_LIMIT_MP_EVENTS', os.getenv('RATE_LIMIT_MP_EVENTS', '60 per minute'))
    app.config.setdefault('PAIR_ACTION_TOKEN_TTL_DAYS', parse_int(os.getenv('PAIR_ACTION_TOKEN_TTL_DAYS', '7'), default=7))
    app.config.setdefault('API_TOKEN_TTL_DAYS', parse_int(os.getenv('API_TOKEN_TTL_DAYS', '30'), default=30))
    app.config.setdefault('SHORT_CODE_TTL_DAYS', parse_int(os.getenv('SHORT_CODE_TTL_DAYS', '7'), default=7))

    if not app.config['DEBUG'] and app.config['RATE_LIMIT_STORAGE_URI'].startswith('memory://'):
        logger.warning(
            "RATE_LIMIT_STORAGE_URI uses memory://; set REDIS_URL or RATE_LIMIT_STORAGE_URI for multi-process safety."
        )

    if pair_token_pepper:
        app.config['PAIR_TOKEN_PEPPER'] = pair_token_pepper
    elif secret_key and not secret_key_is_generated:
        app.config['PAIR_TOKEN_PEPPER'] = secret_key
        logger.warning("PAIR_TOKEN_PEPPER 未配置，已使用 SECRET_KEY 作为 pepper。建议设置独立的 PAIR_TOKEN_PEPPER。")
    else:
        pepper_path = os.path.join(app.instance_path, 'pair_token_pepper.txt')
        try:
            with open(pepper_path, 'r', encoding='utf-8') as handle:
                pair_token_pepper = handle.read().strip()
        except FileNotFoundError:
            pair_token_pepper = ''
        except OSError as exc:
            pair_token_pepper = ''
            logger.warning("读取 pepper 文件失败: %s", exc)

        if not pair_token_pepper:
            pair_token_pepper = secrets.token_urlsafe(32)
            try:
                os.makedirs(app.instance_path, exist_ok=True)
                with open(pepper_path, 'w', encoding='utf-8') as handle:
                    handle.write(pair_token_pepper)
                try:
                    os.chmod(pepper_path, 0o600)
                except OSError as exc:
                    logger.debug("Unable to chmod pepper file: %s", exc)
                logger.warning("PAIR_TOKEN_PEPPER 未配置，已生成并持久化随机值至 %s。", pepper_path)
            except OSError as exc:
                logger.warning("写入 pepper 文件失败: %s", exc)
        else:
            logger.warning("PAIR_TOKEN_PEPPER 未配置，已从 %s 读取持久化值。", pepper_path)

        app.config['PAIR_TOKEN_PEPPER'] = pair_token_pepper

    app.config.setdefault('SHORT_CODE_FAIL_MAX', parse_int(os.getenv('SHORT_CODE_FAIL_MAX', '5'), default=5))
    app.config.setdefault(
        'SHORT_CODE_FAIL_WINDOW_MINUTES',
        parse_int(os.getenv('SHORT_CODE_FAIL_WINDOW_MINUTES', '30'), default=30)
    )
    app.config.setdefault(
        'SHORT_CODE_LOCK_MINUTES',
        parse_int(os.getenv('SHORT_CODE_LOCK_MINUTES', '30'), default=30)
    )

    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    if not app.config.get('SQLALCHEMY_DATABASE_URI', '').startswith('sqlite'):
        app.config.setdefault('SQLALCHEMY_ENGINE_OPTIONS', {
            'pool_pre_ping': True,
            'pool_size': 10,
            'pool_recycle': 3600,
            'max_overflow': 20
        })
    else:
        app.config.pop('SQLALCHEMY_ENGINE_OPTIONS', None)

    if qweather_auth_mode == 'disabled':
        logger.warning("QWeather 已禁用，天气API将使用 Open-Meteo 或规则兜底。")
    if not amap_js_key:
        logger.warning("AMAP_JS_API_KEY 未配置，浏览器地图已禁用")
    if not amap_service_key:
        logger.warning("AMAP_WEB_SERVICE_KEY 未配置，地理编码已禁用")
    if not amap_security_js_code:
        logger.warning("AMAP_SECURITY_JS_CODE 未配置，地图安全密钥将无法使用")
    if not siliconflow_key:
        logger.warning("SILICONFLOW_API_KEY 未配置，AI问答将不可用")

    app.config.setdefault('SENTRY_DSN', _normalized_env_value('SENTRY_DSN', ''))
    app.config.setdefault('SENTRY_ENVIRONMENT', _normalized_env_value('SENTRY_ENVIRONMENT', ''))
    app.config.setdefault('SENTRY_RELEASE', _normalized_env_value('SENTRY_RELEASE', ''))
    app.config.setdefault(
        'SENTRY_TRACES_SAMPLE_RATE',
        parse_float(os.getenv('SENTRY_TRACES_SAMPLE_RATE', '0'), default=0.0)
    )
    app.config.setdefault('SENTRY_SEND_PII', parse_bool(os.getenv('SENTRY_SEND_PII', '0'), default=False))

    _configure_sentry(app, logger)

    # Static caching (safe with template-level cache busting via url_for(..., v=...)).
    app.config.setdefault(
        'STATIC_CACHE_MAX_AGE_SECONDS',
        parse_int(os.getenv('STATIC_CACHE_MAX_AGE_SECONDS', '2592000'), default=2592000)  # 30 days
    )

    _apply_daybreak_security_config(app)


def _apply_daybreak_security_config(app):
    """Set Daybreak security defaults without overriding values already configured."""
    app.config.setdefault(
        'LOGIN_GLOBAL_ALERT_FAILURES',
        parse_int(os.getenv('LOGIN_GLOBAL_ALERT_FAILURES', '25'), default=25),
    )
    app.config.setdefault(
        'API_TOKEN_MAX_ACTIVE',
        parse_int(os.getenv('API_TOKEN_MAX_ACTIVE', '5'), default=5),
    )
    app.config.setdefault(
        'API_TOKEN_MAX_PER_USER',
        parse_int(os.getenv('API_TOKEN_MAX_PER_USER', '20'), default=20),
    )
    app.config.setdefault(
        'API_TOKEN_REVOKED_RETENTION_DAYS',
        parse_int(os.getenv('API_TOKEN_REVOKED_RETENTION_DAYS', '7'), default=7),
    )

    app.config.setdefault(
        'USAGE_EVENT_RETENTION_DAYS',
        parse_int(os.getenv('USAGE_EVENT_RETENTION_DAYS', '90'), default=90),
    )
    app.config.setdefault(
        'USAGE_EVENT_MAX_PER_USER',
        parse_int(os.getenv('USAGE_EVENT_MAX_PER_USER', '1000'), default=1000),
    )
    # 正式用户按 user_id 计日配额。游客/匿名没有 users 主键，
    # enforce_quota 时按受信客户端 IP 复用同一个数字（见 core.usage）。
    app.config.setdefault(
        'USAGE_EVENT_DAILY_PER_USER',
        parse_int(os.getenv('USAGE_EVENT_DAILY_PER_USER', '200'), default=200),
    )
    app.config.setdefault(
        'USAGE_EVENT_GLOBAL_DAILY_LIMIT',
        parse_int(os.getenv('USAGE_EVENT_GLOBAL_DAILY_LIMIT', '10000'), default=10000),
    )
    app.config.setdefault(
        'USAGE_EXPORT_MAX_ROWS',
        parse_int(os.getenv('USAGE_EXPORT_MAX_ROWS', '2000'), default=2000),
    )
    app.config.setdefault(
        'RATE_LIMIT_EVENTS',
        (os.getenv('RATE_LIMIT_EVENTS') or '30 per minute').strip(),
    )

    app.config.setdefault(
        'COMMUNITY_MIN_SAMPLE_SIZE',
        parse_int(os.getenv('COMMUNITY_MIN_SAMPLE_SIZE', '10'), default=10),
    )
    app.config.setdefault(
        'PAIR_ACTION_SESSION_TTL_SECONDS',
        parse_int(os.getenv('PAIR_ACTION_SESSION_TTL_SECONDS', '43200'), default=43200),
    )
    app.config.setdefault(
        'RATE_LIMIT_PAIR_CREDENTIAL_MANAGE',
        (os.getenv('RATE_LIMIT_PAIR_CREDENTIAL_MANAGE') or '10 per hour').strip(),
    )

    app.config.setdefault(
        'PASSWORD_MIN_LENGTH',
        parse_int(os.getenv('PASSWORD_MIN_LENGTH', '8'), default=8),
    )
    app.config.setdefault(
        'RATE_LIMIT_REGISTER',
        (os.getenv('RATE_LIMIT_REGISTER') or '3 per hour').strip(),
    )
    app.config.setdefault(
        'RATE_LIMIT_REGISTER_DAILY',
        (os.getenv('RATE_LIMIT_REGISTER_DAILY') or '10 per day').strip(),
    )
    app.config.setdefault(
        'REGISTER_DAILY_LIMIT',
        parse_int(os.getenv('REGISTER_DAILY_LIMIT', '200'), default=200),
    )
    app.config.setdefault(
        'REGISTER_SHARD_COUNT',
        parse_int(os.getenv('REGISTER_SHARD_COUNT', '16'), default=16),
    )
    app.config.setdefault(
        'REGISTER_SHARD_DAILY_LIMIT',
        parse_int(os.getenv('REGISTER_SHARD_DAILY_LIMIT', '40'), default=40),
    )
    app.config.setdefault(
        'REGISTER_CHALLENGE_REQUIRED',
        parse_bool(os.getenv('REGISTER_CHALLENGE_REQUIRED', '1'), default=True),
    )
    app.config.setdefault(
        'REGISTER_CHALLENGE_TTL_SECONDS',
        parse_int(os.getenv('REGISTER_CHALLENGE_TTL_SECONDS', '600'), default=600),
    )

    app.config.setdefault(
        'WEATHER_SYNC_BYPASS',
        parse_bool(os.getenv('WEATHER_SYNC_BYPASS', '0'), default=False),
    )
    app.config.setdefault(
        'WEATHER_UPSTREAM_HOURLY_LIMIT',
        parse_int(os.getenv('WEATHER_UPSTREAM_HOURLY_LIMIT', '300'), default=300),
    )
    app.config.setdefault(
        'WEATHER_UPSTREAM_DAILY_LIMIT',
        parse_int(os.getenv('WEATHER_UPSTREAM_DAILY_LIMIT', '2000'), default=2000),
    )
    app.config.setdefault(
        'WEATHER_UPSTREAM_MONTHLY_LIMIT',
        parse_int(os.getenv('WEATHER_UPSTREAM_MONTHLY_LIMIT', '40000'), default=40000),
    )
    app.config.setdefault(
        'WEATHER_MAX_INFLIGHT',
        parse_int(os.getenv('WEATHER_MAX_INFLIGHT', '6'), default=6),
    )
    app.config.setdefault(
        'NOWCAST_CACHE_TTL_SECONDS',
        parse_int(os.getenv('NOWCAST_CACHE_TTL_SECONDS', '600'), default=600),
    )

    app.config.setdefault(
        'MAP_UPSTREAM_HOURLY_LIMIT',
        parse_int(os.getenv('MAP_UPSTREAM_HOURLY_LIMIT', '200'), default=200),
    )
    app.config.setdefault(
        'MAP_UPSTREAM_DAILY_LIMIT',
        parse_int(os.getenv('MAP_UPSTREAM_DAILY_LIMIT', '1000'), default=1000),
    )
    app.config.setdefault(
        'MAP_UPSTREAM_MONTHLY_LIMIT',
        parse_int(os.getenv('MAP_UPSTREAM_MONTHLY_LIMIT', '15000'), default=15000),
    )
    app.config.setdefault(
        'MAP_MAX_INFLIGHT',
        parse_int(os.getenv('MAP_MAX_INFLIGHT', '6'), default=6),
    )
    app.config.setdefault(
        'AMAP_PROXY_CACHE_TTL_SECONDS',
        parse_int(os.getenv('AMAP_PROXY_CACHE_TTL_SECONDS', '300'), default=300),
    )

    app.config.setdefault(
        'HSTS_ENABLED',
        parse_bool(os.getenv('HSTS_ENABLED', '0'), default=False),
    )
    app.config.setdefault(
        'HSTS_MAX_AGE_SECONDS',
        parse_int(os.getenv('HSTS_MAX_AGE_SECONDS', '31536000'), default=31536000),
    )
    app.config.setdefault(
        'HSTS_INCLUDE_SUBDOMAINS',
        parse_bool(os.getenv('HSTS_INCLUDE_SUBDOMAINS', '1'), default=True),
    )
