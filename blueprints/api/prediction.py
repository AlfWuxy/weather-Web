"""机器学习、DLNM 和慢病风险的 Web 接口。"""
from flask import current_app, jsonify, request
from flask_login import current_user, login_required
from core.constants import DEFAULT_CITY_LABEL
from core.guest import is_guest_user
from core.security import rate_limit_key
from core.time_utils import now_local
from core.weather import (
    ensure_user_location_valid,
    get_weather_with_cache,
    normalize_location_name,
)
from core.db_models import Community
from core.extensions import db, limiter
from utils.parsers import safe_json_loads
from utils.error_handlers import handle_api_exception
from utils.validators import sanitize_input
from .responses import (
    API_EXCEPTIONS,
    INPUT_EXCEPTIONS,
    SERVICE_EXCEPTIONS,
    logger,
    validate_risk_weather,
)


def _normalize_sunshine_seconds(payload):
    """Normalize sunshine duration to seconds.

    Accepted input fields (API contract):
    - sunshine_duration_seconds (preferred)
    - sunshine_duration_hours

    Legacy compatibility:
    - sunshine_hours is treated as *hours* only.
    - values > 24 are considered ambiguous and rejected to avoid unit confusion.
    """
    default_seconds = 20000.0
    if not isinstance(payload, dict):
        return default_seconds

    if payload.get('sunshine_duration_seconds') is not None:
        raw = payload.get('sunshine_duration_seconds')
        as_hours = False
    elif payload.get('sunshine_duration_hours') is not None:
        raw = payload.get('sunshine_duration_hours')
        as_hours = True
    elif payload.get('sunshine_hours') is not None:
        raw = payload.get('sunshine_hours')
        as_hours = True
    else:
        raw = default_seconds
        as_hours = False

    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default_seconds

    if as_hours:
        if value > 24.0:
            raise ValueError(
                "sunshine_hours 已废弃且存在单位歧义；请改用 "
                "sunshine_duration_seconds 或 sunshine_duration_hours"
            )
        value *= 3600.0

    value = max(0.0, min(value, 86400.0))
    return value


@login_required
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_ML', '60 per minute'), key_func=rate_limit_key)
def ml_predict():
    """使用机器学习模型进行疾病风险预测（多分类版本）"""
    try:
        from services.ml_prediction_service import get_ml_service
        ml_service = get_ml_service()

        data = request.get_json() or {}

        # 获取用户信息
        user_info = {
            'age': current_user.age if is_guest_user(current_user) else data.get('age') or current_user.age or 40,
            'gender': current_user.gender if is_guest_user(current_user) else data.get('gender') or current_user.gender or '男'
        }

        sunshine_seconds = _normalize_sunshine_seconds(data)
        # 获取天气信息（扩展版本，支持更多天气因素）
        weather_info = {
            # 温度相关
            'temperature': data.get('temperature', 20),
            'tmean': data.get('tmean', data.get('temperature', 20)),
            'tmin': data.get('tmin', data.get('temperature', 20) - 5),
            'tmax': data.get('tmax', data.get('temperature', 20) + 5),
            'feels_like': data.get('feels_like'),  # 体感温度，可选
            # 湿度
            'humidity': data.get('humidity', 70),
            # 风速
            'wind_speed': data.get('wind_speed', 2.5),
            # 降水量
            'precipitation': data.get('precipitation', 0),
            # 训练特征沿用 sunshine_hours 字段名，但单位统一为秒
            'sunshine_hours': sunshine_seconds,
            'sunshine_duration_seconds': sunshine_seconds,
            # 空气质量
            'aqi': data.get('aqi', 50),
            # 时间
            'month': data.get('month', now_local().month)
        }

        # 执行预测
        result = ml_service.predict_disease_risk(user_info, weather_info)

        if not current_app.config.get('FEATURE_EXPLAIN_OUTPUT'):
            if isinstance(result, dict):
                result.pop('explain', None)
                result.pop('rule_version', None)
                result.pop('triggered_rules', None)

        return jsonify(result)

    except INPUT_EXCEPTIONS as exc:
        # 输入参数错误或数据格式问题
        return handle_api_exception(exc, "ML疾病风险预测参数错误", log=logger, status_code=400)
    except SERVICE_EXCEPTIONS as exc:
        # 运行或依赖异常
        return handle_api_exception(exc, "ML疾病风险预测失败", log=logger)


@login_required
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_ML', '60 per minute'), key_func=rate_limit_key)
def ml_predict_community():
    """使用机器学习模型进行社区风险预测（多分类版本）"""
    try:
        from services.ml_prediction_service import get_ml_service
        ml_service = get_ml_service()

        data = request.get_json() or {}

        # 获取社区信息
        community_id = data.get('community_id')
        if community_id:
            community = db.session.get(Community, community_id)
            if community:
                community_info = {
                    'name': community.name,
                    'elderly_ratio': community.elderly_ratio,
                    'chronic_disease_ratio': community.chronic_disease_ratio,
                    'population': community.population
                }
            else:
                return jsonify({'success': False, 'error': '社区不存在'})
        else:
            community_info = {
                'name': data.get('name', '未知社区'),
                'elderly_ratio': data.get('elderly_ratio', 0.2),
                'chronic_disease_ratio': data.get('chronic_disease_ratio', 0.1),
                'population': data.get('population', 100)
            }

        sunshine_seconds = _normalize_sunshine_seconds(data)
        # 获取天气信息（扩展版本）
        weather_info = {
            # 温度相关
            'temperature': data.get('temperature', 20),
            'tmean': data.get('tmean', data.get('temperature', 20)),
            'tmin': data.get('tmin', data.get('temperature', 20) - 5),
            'tmax': data.get('tmax', data.get('temperature', 20) + 5),
            'feels_like': data.get('feels_like'),
            # 湿度
            'humidity': data.get('humidity', 70),
            # 风速
            'wind_speed': data.get('wind_speed', 2.5),
            # 降水量
            'precipitation': data.get('precipitation', 0),
            # 日照时长（秒）
            'sunshine_hours': sunshine_seconds,
            'sunshine_duration_seconds': sunshine_seconds,
            # 空气质量
            'aqi': data.get('aqi', 50),
            # 时间
            'month': data.get('month', now_local().month)
        }

        # 执行预测
        result = ml_service.predict_community_risk(community_info, weather_info)

        return jsonify(result)

    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "ML社区风险预测失败", log=logger)


def ml_status():
    """获取ML模型状态"""
    try:
        from services.ml_prediction_service import get_ml_service
        ml_service = get_ml_service()
        status = ml_service.get_model_status()
        return jsonify({'success': True, 'status': status})
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "ML模型状态获取失败", log=logger)


@login_required
def dlnm_risk():
    """DLNM风险函数计算"""
    try:
        from services.dlnm_risk_service import get_dlnm_service
        dlnm = get_dlnm_service()

        data = request.get_json() or {}

        # 安全的参数获取和类型转换
        try:
            temperature = float(data.get('temperature', 20))
        except (TypeError, ValueError):
            temperature = 20.0

        disease_type = data.get('disease_type')
        if disease_type and disease_type not in ['respiratory', 'cardiovascular', 'digestive', 'general']:
            disease_type = None

        try:
            age = int(data.get('age')) if data.get('age') is not None else None
        except (TypeError, ValueError):
            age = None

        lag_temps = data.get('lag_temperatures')
        if lag_temps:
            try:
                lag_temps = [float(t) for t in lag_temps]
            except (TypeError, ValueError):
                lag_temps = None

        rr, breakdown = dlnm.calculate_rr(
            temperature,
            lag_temperatures=lag_temps,
            disease_type=disease_type,
            age=age
        )

        # 识别极端天气
        extreme_events = dlnm.identify_extreme_weather_events(temperature)

        return jsonify({
            'success': True,
            'rr': round(rr, 4) if rr else 1.0,
            'breakdown': breakdown,
            'extreme_events': extreme_events,
            'thresholds': dlnm.get_risk_thresholds()
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "DLNM风险计算失败", log=logger)


def dlnm_summary():
    """获取DLNM模型摘要"""
    try:
        from services.dlnm_risk_service import get_dlnm_service
        dlnm = get_dlnm_service()
        return jsonify({
            'success': True,
            'summary': dlnm.get_model_summary()
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "DLNM模型摘要获取失败", log=logger)


@login_required
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_CHRONIC', '60 per minute'), key_func=rate_limit_key)
def chronic_individual():
    """个体慢病风险预测"""
    try:
        from services.chronic_risk_service import get_chronic_service

        chronic_service = get_chronic_service()

        data = request.get_json() or {}

        # 用户信息
        user_info = {
            'age': current_user.age if is_guest_user(current_user) else data.get('age') or current_user.age or 50,
            'gender': current_user.gender if is_guest_user(current_user) else data.get('gender') or current_user.gender or '未知',
            'chronic_diseases': safe_json_loads(current_user.chronic_diseases, []) if is_guest_user(current_user) else data.get('chronic_diseases') or (
                safe_json_loads(current_user.chronic_diseases, [])
            )
        }

        # 天气信息
        if 'weather' in data:
            weather_data = data['weather']
        else:
            city = sanitize_input(data.get('city'), max_length=100)
            if city:
                city = normalize_location_name(city)
            else:
                city = ensure_user_location_valid()
            weather_data, _ = get_weather_with_cache(city)

        invalid_weather_response = validate_risk_weather(weather_data, 'chronic_individual')
        if invalid_weather_response:
            return invalid_weather_response

        # 预测
        result = chronic_service.predict_individual_risk(user_info, weather_data)

        if not current_app.config.get('FEATURE_EXPLAIN_OUTPUT'):
            if isinstance(result, dict):
                result.pop('explain', None)
                result.pop('rule_version', None)
                result.pop('triggered_rules', None)

        return jsonify({
            'success': True,
            'result': result
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "个体慢病风险预测失败", log=logger)


@login_required
def chronic_population():
    """人群分层慢病风险预测"""
    try:
        from services.chronic_risk_service import get_chronic_service

        chronic_service = get_chronic_service()

        data = request.get_json() or {}

        # 天气信息
        if 'weather' in data:
            weather_data = data['weather']
        else:
            city = sanitize_input(data.get('city'), max_length=100)
            if city:
                city = normalize_location_name(city)
            elif current_user.is_authenticated:
                city = ensure_user_location_valid()
            else:
                city = current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
            weather_data, _ = get_weather_with_cache(city)

        invalid_weather_response = validate_risk_weather(weather_data, 'chronic_population')
        if invalid_weather_response:
            return invalid_weather_response

        # 预测
        result = chronic_service.predict_population_risk({}, weather_data)

        return jsonify({
            'success': True,
            'result': result
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "人群慢病风险预测失败", log=logger)


def chronic_rules_version():
    """获取慢病规则库版本"""
    try:
        from services.chronic_risk_service import get_chronic_service
        chronic_service = get_chronic_service()
        return jsonify({
            'success': True,
            'version': chronic_service.get_rules_version()
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "慢病规则版本获取失败", log=logger)
