# -*- coding: utf-8 -*-
"""API routes."""
from datetime import datetime, timedelta
import json
import logging
import math

from flask import current_app, jsonify, request
from flask_login import current_user, login_required

from core.constants import DEFAULT_CITY_LABEL
from core.guest import is_guest_user
from core.normalization import apply_cap_idempotent_gate
from core.notifications import create_notification
from core.security import _is_guest_subject, csrf_failure_response, validate_csrf
from core.time_utils import now_local, today_local, utcnow
from core.weather import (
    ensure_user_location_valid,
    get_qweather_forecast_with_cache,
    get_openmeteo_forecast_with_cache,
    get_user_location_value,
    get_weather_fetcher,
    get_weather_with_cache,
    is_air_quality_available,
    is_qweather_production_ready,
    normalize_location_name,
    weather_source_label
)
from core.db_models import Community, FamilyMember, Pair
from core.extensions import db
from core.usage import log_usage_event
from services import warning_service as _warning_service
from services.alert_temperature import forecast_preparation, verified_forecast
from services.forecast_revision import at_weather_read, resolve_daily
from utils.parsers import parse_date, parse_int, safe_json_loads
from utils.error_handlers import handle_api_exception
from utils.validators import sanitize_input

logger = logging.getLogger(__name__)


GENERIC_ERROR_MESSAGE = '服务暂时不可用，请稍后再试'

# 社区画像敏感字段：未登录与游客（is_guest）一律剥离，与正式用户分叉
_COMMUNITY_LIST_PUBLIC_KEYS = ('name', 'vulnerability_level')
_COMMUNITY_RISK_MAP_PUBLIC_KEYS = (
    'name', 'latitude', 'longitude', 'risk_level',
)
# vulnerability 单村匿名公开键：与 list 对齐，仅名称 + 粗粒度等级
_COMMUNITY_VULN_PUBLIC_KEYS = ('name', 'vulnerability_level')
# 禁止出现在 vulnerability 脱敏视图的敏感键（白名单投影后作二次断言）
_COMMUNITY_DEMOGRAPHIC_KEYS = frozenset({
    'id',
    'location',
    'population',
    'elderly_ratio',
    'chronic_disease_ratio',
    'vulnerability_index',
    'vulnerability_details',
    'green_space_ratio',
    'heat_island_index',
    'medical_accessibility',
    'baseline_visits',
    'latitude',
    'longitude',
})


def _is_anonymous_or_guest():
    """未登录或 is_guest：与正式用户分叉，不得看社区人口/老龄/慢病等画像。

    规则（与 V1-A09 / P4 约定一致）：
    - 未登录（``current_user.is_authenticated`` 为假）→ True
    - 游客（``is_guest_user`` / ``is_guest`` / role=guest / id 前缀 guest:）→ True
      **与未登录完全同一策略**，避免 ``is_authenticated=True`` 的 guest 绕过脱敏
    - 正式登录用户 → False
    """
    if not getattr(current_user, 'is_authenticated', False):
        return True
    # is_guest_user 覆盖 GuestUser.is_guest；_is_guest_subject 再兜 role / id 前缀
    if is_guest_user(current_user) or _is_guest_subject():
        return True
    return False


def _viewer_can_see_community_demographics():
    """是否可看社区人口/老龄/慢病等画像字段（正式用户 True）。"""
    return not _is_anonymous_or_guest()


def _redact_community_list_item(item):
    """社区 list 条目脱敏：仅保留 name（及可选 vulnerability_level）。"""
    if not isinstance(item, dict):
        return item
    return {k: item.get(k) for k in _COMMUNITY_LIST_PUBLIC_KEYS if k in item}


def _redact_community_risk_map_item(item):
    """risk-map 条目脱敏：保留地名/坐标/风险等级，去掉 population 与精确 VI。"""
    if not isinstance(item, dict):
        return item
    return {k: item.get(k) for k in _COMMUNITY_RISK_MAP_PUBLIC_KEYS if k in item}


def _community_vulnerability_summary(profile, community_name):
    """单村 vulnerability 脱敏摘要：仅 name + vulnerability_level。"""
    if not isinstance(profile, dict):
        profile = {}
    details = profile.get('vulnerability_details')
    level = None
    if isinstance(details, dict):
        level = details.get('level') or details.get('vulnerability_level')
    if level is None:
        level = profile.get('vulnerability_level') or profile.get('risk_level')
    out = {'name': profile.get('name') or community_name}
    if level is not None:
        out['vulnerability_level'] = level
    # 白名单二次裁剪，防止误塞敏感键
    return {k: out[k] for k in _COMMUNITY_VULN_PUBLIC_KEYS if k in out}


def _redact_community_profile(profile, community_name=None):
    """单村 vulnerability profile 脱敏：白名单仅 name + vulnerability_level。

    说明：
    - 不用「删敏感键留其余」：旧实现会漏出 id / location / baseline_visits 等。
    - vulnerability_level 从 vulnerability_details.level 或顶层字段提取。
    """
    return _community_vulnerability_summary(profile, community_name)

INPUT_EXCEPTIONS = (ValueError, KeyError, TypeError, json.JSONDecodeError)
SERVICE_EXCEPTIONS = (RuntimeError, FileNotFoundError, OSError, TimeoutError)
API_EXCEPTIONS = INPUT_EXCEPTIONS + SERVICE_EXCEPTIONS


def _weather_unavailable_response(weather_data=None, message=None):
    """风险计算只允许使用真实和风实况；不可用时停止生成结论。"""
    source = weather_source_label(weather_data)
    payload = {
        'success': False,
        'error': 'weather_unavailable',
        'message': message or '天气正在更新，风险等级暂不显示，请稍后再试。',
        'weather_source': source or 'unknown',
        'is_mock': bool(weather_data.get('is_mock')) if isinstance(weather_data, dict) else None,
    }
    return jsonify(payload), 503


def _validate_qweather_for_risk(weather_data, context, require_air_quality=False):
    """校验风险计算输入，防止 demo/mock/fallback 数据污染结果。"""
    production_ready = is_qweather_production_ready(weather_data)
    air_ready = is_air_quality_available(weather_data)
    if production_ready and (air_ready or not require_air_quality):
        return None
    logger.warning(
        "%s rejected weather data: source=%s is_mock=%s production_ready=%s air_ready=%s",
        context,
        weather_source_label(weather_data),
        weather_data.get('is_mock') if isinstance(weather_data, dict) else None,
        production_ready,
        air_ready,
    )
    return _weather_unavailable_response(weather_data)


def _server_weather_for_risk(data):
    """生产风险链只信任服务端天气；测试环境保留显式 fixture 注入。"""
    if (
        current_app.config.get('TESTING')
        and isinstance(data, dict)
        and isinstance(data.get('weather'), dict)
    ):
        return dict(data['weather'])
    city = sanitize_input((data or {}).get('city'), max_length=100)
    if city:
        city = normalize_location_name(city)
    elif current_user.is_authenticated:
        city = ensure_user_location_valid()
    else:
        city = current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
    weather_data, _ = get_weather_with_cache(city)
    return weather_data

PILOT_EVENT_TYPES = {
    'pair_created',
    'elder_profile_created',
    'elder_profile_updated',
    'template_view',
    'template_copy',
    'push_sent',
    'push_failed',
    'push_click',
    'feedback_submitted',
    'help_flagged',
    'checkin_confirmed',
    'wxoa_land',
}
_PILOT_EVENT_TYPES = PILOT_EVENT_TYPES
CLIENT_EVENT_TYPES = {
    'template_view',
    'template_copy',
    'feedback_submitted',
}
EVENT_META_MAX_CHARS = 2048


def _parse_positive_event_id(value, error_code):
    """严格解析客户端埋点关联 ID，拒绝布尔值和小数被隐式转换。"""
    if isinstance(value, bool):
        raise ValueError(error_code)
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdecimal():
        parsed = int(value.strip())
    else:
        raise ValueError(error_code)
    if parsed <= 0:
        raise ValueError(error_code)
    return parsed


def _handle_api_error(exc, context_msg, include_details=None):
    """统一处理API异常（兼容旧调用）"""
    return handle_api_exception(
        exc,
        context_msg,
        log=logger,
        include_details=include_details,
    )


def _api_csrf_protect():
    if request.method == 'POST' and not validate_csrf():
        return csrf_failure_response()


def _normalize_sunshine_seconds(payload):
    """兼容旧客户端的小时字段，仅做单位检查，预测不采用请求中的天气值。"""
    from services.ml_prediction_service import sunshine_seconds
    return sunshine_seconds(payload, allow_legacy=True)


# ======================== 天气/社区基础API ========================

def _public_weather_input():
    """只向气象服务传递既定公共点，不把查询者的个人地点发往上游。"""
    location = request.args.get('location') or DEFAULT_CITY_LABEL
    if len(request.args.getlist('location')) > 1 or not _warning_service.reference_location(location):
        return None
    return DEFAULT_CITY_LABEL


def _public_weather_fields(data):
    """未知字段、附带定位、历史空气质量及原始报文均不回传。"""
    from core.heat_inputs import parse_stamp
    source = data.get('data_source', data.get('source'))
    obs = parse_stamp(data.get('observed_at'))
    updated = parse_stamp(data.get('temperature_range_updated_at')) if data.get('temperature_max') is not None else None
    air = parse_stamp(data.get('air_observed_at')) if data.get('air_quality_available') is True else None
    return {
        'location': DEFAULT_CITY_LABEL, 'data_source': source, 'is_mock': False,
        'temperature': data.get('temperature'), 'temperature_unit': '°C',
        'temperature_max': data.get('temperature_max'), 'temperature_min': data.get('temperature_min'),
        'temperature_range_updated_at': updated.isoformat() if updated else None,
        'temperature_range_date': data.get('temperature_range_date') if updated else None,
        'temperature_range_source': 'daily' if updated else 'unavailable',
        'humidity': data.get('humidity'), 'pressure': data.get('pressure'),
        'condition': data.get('weather_condition') or None, 'wind_speed': data.get('wind_speed'),
        'wind_speed_unit': 'm/s', 'observed_at': obs.isoformat() if obs else None,
        'observed_at_kind': 'model_valid_time' if source == 'Open-Meteo' else 'observation',
        'aqi': data.get('aqi') if air else None, 'pm25': data.get('pm25') if air else None,
        'aqi_standard': 'cn-mee' if air else None, 'pm25_unit': 'μg/m³' if air else None,
        'air_quality_available': bool(air), 'air_observed_at': air.isoformat() if air else None,
    }


def _api_current_weather():
    """实况与当天日预报分别验时。保留旧客户端的 200 响应，失败明确标记不可用。"""
    from core.heat_inputs import heat_notice, outdoor_notices
    from services.reference_weather import validated_reference_weather
    location = _public_weather_input()
    if not location:
        return jsonify(success=False, error='location_out_of_scope', data=None), 400
    try:
        raw, cached = get_weather_with_cache(location)
        now = utcnow()
        data = validated_reference_weather(raw, now)
    except Exception:
        logger.warning('公共点天气请求暂不可用')
        data = {}
    if not data or (data.get('temperature') is None and data.get('temperature_max') is None):
        return jsonify(success=False, data=None, error='weather_unavailable', message='暂无可核实的天气数据。')
    fields = _public_weather_fields(data)
    fields.update(from_cache=bool(cached), current_available=fields['temperature'] is not None,
                  heat_notice=heat_notice(data, at=now), outdoor_notices=outdoor_notices(data, at=now))
    result = jsonify(success=True, data=fields)
    result.headers['Cache-Control'] = 'no-store'
    return result


def _api_weather_nowcast():
    """未来逐小时的模式预报。只接受明确的参考点和整数时长。"""
    from core.weather import is_demo_mode
    from services.forecast_batches import configured_point
    from services.weather_service import nowcast_for_display
    location = _public_weather_input()
    if not location:
        return jsonify(success=False, error='location_out_of_scope'), 400
    hours = _integer_in_range(request.args.get('hours', 6), 1, 24)
    if hours is None or len(request.args.getlist('hours')) > 1:
        return jsonify(success=False, error='invalid_hours'), 400
    missing = {'available': False, 'timeline': []}
    try:
        fetcher = get_weather_fetcher()
        raw = fetcher.get_short_term_nowcast(location, hours=hours) if fetcher and not is_demo_mode() else None
        served_at = utcnow()
        nowcast = nowcast_for_display(raw, hours, configured_point(), served_at)
    except Exception:
        logger.warning('公共点逐小时预报暂不可用')
        served_at, nowcast = utcnow(), None
    if not isinstance(nowcast, dict) or nowcast.get('available') is not True:
        nowcast = missing
    result = jsonify(success=True, data=nowcast, served_at=served_at.isoformat())
    result.headers['Cache-Control'] = 'no-store'
    return result


def api_v1_current_weather():
    """获取当前天气（v1）"""
    return _api_current_weather()


def api_current_weather():
    """获取当前天气（兼容）"""
    return api_v1_current_weather()


def _api_community_risk_map():
    """保留旧接口的键。资料待核时不回填导入表中的人口、坐标或等级。"""
    from services.community_risk_service import get_community_service

    rich = _viewer_can_see_community_demographics()
    data = get_community_service(include_residents=rich).map_directory(include_residents=rich)
    if not rich:
        data = [_redact_community_risk_map_item(item) for item in data]
    response = jsonify(success=True, data=data)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def api_v1_community_risk_map():
    """获取社区风险地图数据（v1）"""
    return _api_community_risk_map()


def api_community_risk_map():
    """获取社区风险地图数据（兼容）"""
    return api_v1_community_risk_map()


def _api_disease_weather_stats():
    """疾病与天气相关性统计"""
    # 这里应该实现复杂的统计分析
    return jsonify({'success': True, 'data': {}})


def api_v1_disease_weather_stats():
    """疾病与天气相关性统计（v1）"""
    return _api_disease_weather_stats()


def api_disease_weather_stats():
    """疾病与天气相关性统计（兼容）"""
    return api_v1_disease_weather_stats()


# ======================== ML预测API ========================

def _visit_category_response(*, community=False):
    """类别对照只读核验过的历史日。当前天气单列，失败互不影响。"""
    from services.ml_prediction_service import current_weather_reference, get_ml_service

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, error='invalid_request'), 400
    try:
        _normalize_sunshine_seconds(data)
    except ValueError:
        return jsonify(success=False, error='invalid_sunshine_units'), 400

    service = get_ml_service()
    if community:
        from services.user._helpers import _community_access_allowed
        key = data.get('community_id')
        if type(key) is str and key.isascii() and key.isdigit() and len(key) <= 10:
            key = int(key)
        if type(key) is not int or not 0 < key < 2**31:
            return jsonify(success=False, error='invalid_community'), 400
        entry = db.session.get(Community, key)
        if entry is None or not _community_access_allowed(entry.name):
            return jsonify(success=False, error='community_unavailable'), 403
        result = service.predict_community_risk(entry.name)
    else:
        # 0 岁为有效值，空年龄与未知性别均不得替代成固定档案。
        result = service.predict_disease_risk({
            'age': data.get('age', current_user.age), 'gender': data.get('gender', current_user.gender),
        })
    fields = (
        'success', 'status', 'reason', 'error', 'service_role', 'disclaimer', 'predictions',
        'reference_kind', 'reference_date', 'reference_hour', 'source', 'probability_sum',
    )
    output = {key: result[key] for key in fields if key in result}
    output['weather_reference'] = current_weather_reference(get_weather_with_cache)
    return jsonify(output)


def _api_ml_predict():
    return _visit_category_response()


@login_required
def api_v1_ml_predict():
    """历史就诊类别构成对照（v1）"""
    return _api_ml_predict()


def api_ml_predict():
    """历史就诊类别构成对照（兼容）"""
    return api_v1_ml_predict()


def _api_ml_predict_community():
    return _visit_category_response(community=True)


@login_required
def api_v1_ml_predict_community():
    """按常住人口构成加权的历史类别对照（v1）"""
    return _api_ml_predict_community()


def api_ml_predict_community():
    """按常住人口构成加权的历史类别对照（兼容）"""
    return api_v1_ml_predict_community()


def _api_ml_status():
    """只公开任务和可用性，避免配置文件的旧随机切分指标被当成线上成绩。"""
    from services.ml_prediction_service import get_ml_service
    raw = get_ml_service().get_model_status()
    fields = ('model_loaded', 'loaded', 'model_name', 'model_type', 'service_role', 'disclaimer',
              'reference_available', 'reference_date', 'reference_hour')
    status = {key: raw[key] for key in fields if key in raw}
    status['availability'] = 'available' if raw.get('reference_available') is True else 'unavailable'
    return jsonify(success=True, status=status)


def api_v1_ml_status():
    """获取ML模型状态（v1）"""
    return _api_ml_status()


def api_ml_status():
    """获取ML模型状态（兼容）"""
    return api_v1_ml_status()


# ======================== DLNM风险预测API ========================

def _api_dlnm_risk():
    """DLNM风险函数计算"""
    try:
        from services.dlnm_risk_service import get_dlnm_service

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(success=False, error='invalid_payload'), 400

        temperature, temp_err = _parse_api_temperature(data.get('temperature'))
        if temp_err:
            err_code, err_msg = temp_err
            return jsonify({
                'success': False,
                'error': err_code,
                'message': err_msg,
            }), 400

        disease_type = data.get('disease_type')
        if disease_type is not None and disease_type not in ('respiratory', 'cardiovascular', 'digestive', 'general'):
            return jsonify(success=False, error='invalid_disease_type'), 400
        age = _integer_in_range(data.get('age'), 0, 120)
        if 'age' in data and data['age'] is not None and age is None:
            return jsonify(success=False, error='invalid_age'), 400

        lag_temps, lag_err = _parse_lag_temperatures(data.get('lag_temperatures'))
        if lag_err:
            err_code, err_msg = lag_err
            return jsonify({
                'success': False,
                'error': err_code,
                'message': err_msg,
            }), 400

        dlnm = get_dlnm_service()
        # 这里只能解释群体曲线。既有 60 岁以上样本不再按个人年龄、病种二次放大。
        rr, breakdown = dlnm.calculate_rr(temperature, lag_temperatures=lag_temps)
        usable = (not isinstance(rr, bool) and isinstance(rr, (int, float))
                  and math.isfinite(rr) and rr > 0)
        if (age is not None or disease_type not in (None, 'general')) and usable:
            aligned = (breakdown.get('is_cases_60plus_aligned') is True
                       and breakdown.get('outcome_scope') in ('cases_60plus', 'cases_60plus_dedup'))
            if disease_type not in (None, 'general'):
                reason = 'disease_specific_curve_unavailable'
            elif age < 60:
                reason = 'age_out_of_scope'
            elif not aligned:
                reason = 'outcome_not_aligned'
            else:
                reason = None
            if reason:
                usable = False
                breakdown = {'status': 'unavailable', 'reason': reason}

        # 识别极端天气
        extreme_events = dlnm.identify_extreme_weather_events(temperature)

        return jsonify({
            'success': True,
            'rr': round(rr, 4) if usable else None,
            'available': usable, 'scope': 'population_curve', 'individual_adjustment': False,
            'breakdown': breakdown,
            'extreme_events': extreme_events,
            'thresholds': dlnm.get_risk_thresholds()
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "DLNM风险计算失败", log=logger)


@login_required
def api_v1_dlnm_risk():
    """DLNM风险函数计算（v1）"""
    return _api_dlnm_risk()


def api_dlnm_risk():
    """DLNM风险函数计算（兼容）"""
    return api_v1_dlnm_risk()


def _api_dlnm_summary():
    """获取DLNM模型摘要"""
    try:
        from services.dlnm_risk_service import get_dlnm_service
        dlnm = get_dlnm_service()
        summary = dlnm.get_model_summary()
        summary = dict(summary) if isinstance(summary, dict) else {}
        summary.pop('profile_path', None)
        return jsonify({
            'success': True,
            'summary': summary
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "DLNM模型摘要获取失败", log=logger)


def api_v1_dlnm_summary():
    """获取DLNM模型摘要（v1）"""
    return _api_dlnm_summary()


def api_dlnm_summary():
    """获取DLNM模型摘要（兼容）"""
    return api_v1_dlnm_summary()


# ======================== 7天预测API ========================

def _api_forecast_7day():
    """一整批经核对的预报，或用户明确提供的七个气温情景。两者均不写归档。"""
    from core.heat_inputs import measurement
    from services.forecast_batches import ReviewClock, obtain_week, verified_week_time
    from services.town_forecast import resolve_week_scope, town_week
    from services.forecast_service import is_clinic_reviewer, verify_week_review
    from core.hourly_reference_points import POINTS
    from services.forecast_service import get_forecast_service

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, error='invalid_payload', message='请提交 JSON 对象。'), 400
    start = today_local()
    context, code = {}, None
    scenario = 'forecast_temps' in data
    if data.get('mode', 'weather') not in ('weather', 'clinic_review'):
        return jsonify(success=False, error='invalid_mode'), 400
    review = data.get('mode') == 'clinic_review'
    if review and not is_clinic_reviewer():
        return jsonify(success=False, error='review_only'), 403
    if review and (request.args or set(data) - {'mode', 'point', 'city'}):
        return jsonify(success=False, error='invalid_review_request'), 400
    clock = ReviewClock() if review else None
    if review:
        clock.read()
    if scenario:
        if review or 'point' in data:
            return jsonify(success=False, error='ambiguous_inputs'), 400
        rows = data['forecast_temps']
        if not isinstance(rows, list) or any(measurement(value) is None for value in rows):
            return jsonify(success=False, error='invalid_forecast_temps', message='请提供七个有效气温。'), 400
        if len(rows) != 7:
            return jsonify(success=False, error='invalid_forecast_temps_length', message='请提供完整七天。'), 400
        rows = [float(value) for value in rows]
        source = 'provided_forecast_temps'
    else:
        try:
            if 'point' in data and data['point'] is None:
                raise ValueError('invalid_reference')
            code = resolve_week_scope(data.get('point'), data.get('city'))
        except ValueError:
            return jsonify(success=False, error='location_out_of_scope', message='请选一个都昌县公共参考点。'), 400
        if code is not None:
            if review:
                return jsonify(success=False, error='point_out_of_scope'), 400
            if is_guest_user(current_user):
                return jsonify(success=False, error='guest_restricted'), 403
            rows, meta = town_week(code)
        else:
            rows, meta = obtain_week(DEFAULT_CITY_LABEL, get_qweather_forecast_with_cache,
                                     get_openmeteo_forecast_with_cache, review_clock=clock)
        if not rows:
            return jsonify(success=False, error='forecast_data_incomplete',
                           message='暂时没有可核实的完整七天预报，请稍后重试。'), 503
        context = {'forecast_meta': meta, 'reference_code': code, 'review_clock': clock,
                   'include_history': code is None, 'clinic_review': review}
        source = meta['source']
    try:
        forecasts, summary = get_forecast_service().generate_7day_forecast(
            rows, start_date=start, context=context,
        )
        if not scenario:
            verified_week_time(rows, meta, start, code, review_clock=clock)
            if review:
                verify_week_review(forecasts, summary, clock)
    except ValueError:
        return jsonify(success=False, error='forecast_unavailable',
                       message='预报已过期或内容不完整，请重新查询。'), 503
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "七日预报暂不可用", log=logger)
    result = jsonify(success=True, forecasts=forecasts, summary=summary, data_source=source,
                     location=None if scenario else POINTS[code].name if code else DEFAULT_CITY_LABEL,
                     reference_code=code, scenario=scenario,
                     update_time=None if scenario else meta['update_time'],
                     update_time_kind=None if scenario else meta['update_time_kind'])
    result.headers['Cache-Control'] = 'private, no-store'
    return result


@login_required
def api_v1_forecast_7day():
    """获取未来7天健康预测（v1）"""
    return _api_forecast_7day()


def api_forecast_7day():
    """获取未来7天健康预测（兼容）"""
    return api_v1_forecast_7day()


def _parse_api_temperature(raw_value):
    """Fail-closed 解析必需气温参数，禁止静默回退到默认 T=20。"""
    if raw_value is None or raw_value == '':
        return None, ('missing_temperature', '缺少必填温度参数 temperature')
    if isinstance(raw_value, bool):
        return None, ('invalid_temperature', 'temperature 必须是有限数字')
    try:
        parsed = float(raw_value)
    except (TypeError, ValueError, OverflowError):
        return None, ('invalid_temperature', 'temperature 必须是有限数字')
    if not math.isfinite(parsed) or parsed < -90.0 or parsed > 60.0:
        return None, ('invalid_temperature', 'temperature 必须是 -90~60°C 之间的有限数字')
    return parsed, None


def _parse_lag_temperatures(raw_lags):
    """Fail-closed 解析滞后气温列表。"""
    if raw_lags is None:
        return None, None
    if not isinstance(raw_lags, list):
        return None, ('invalid_lag_temperatures', 'lag_temperatures 必须是数字列表')
    parsed = []
    for item in raw_lags:
        if item is None:
            parsed.append(None)
            continue
        if isinstance(item, bool):
            return None, ('invalid_lag_temperatures', 'lag_temperatures 包含无效布尔值')
        try:
            val = float(item)
        except (TypeError, ValueError, OverflowError):
            return None, ('invalid_lag_temperatures', 'lag_temperatures 必须是有限数字列表')
        if not math.isfinite(val) or val < -90.0 or val > 60.0:
            return None, ('invalid_lag_temperatures', 'lag_temperatures 必须是有效范围内的有限数字列表')
        parsed.append(val)
    return parsed, None


def _integer_in_range(value, low, high):
    if type(value) is str and len(value) <= 3 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and low <= value <= high else None


def _api_forecast_daily():
    """排班复核只用服务端登记的预报版本。温度输入永远是独立的情景。"""
    from services.forecast_service import get_forecast_service, is_clinic_reviewer

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, error='invalid_payload', message='请求体必须是 JSON 对象。'), 400
    try:
        if data.get('mode') == 'clinic_review':
            if not is_clinic_reviewer():
                return jsonify(success=False, error='review_only'), 403
            lead = _integer_in_range(data.get('lead', 0), 0, 6)
            if lead is None or request.args or set(data) - {'mode', 'lead'}:
                return jsonify(success=False, error='invalid_review_request'), 400
            from core.heat_inputs import LOCAL
            from services.forecast_batches import ReviewClock
            clock = ReviewClock()
            stamp = clock.read()
            target = stamp.astimezone(LOCAL).date() + timedelta(days=lead) if stamp else None
            result = get_forecast_service().forecast_clinic_day(target, lead, review_clock=clock)
            response = jsonify(success=True, prediction=result, available=result['status'] == 'review_only')
        else:
            if data.get('mode', 'scenario') != 'scenario':
                return jsonify(success=False, error='invalid_mode'), 400
            temperature, temp_err = _parse_api_temperature(data.get('temperature'))
            lags, lag_err = _parse_lag_temperatures(data.get('lag_temperatures'))
            if temp_err or lag_err:
                code, msg = temp_err or lag_err
                return jsonify(success=False, error=code, message=msg), 400
            today = today_local()
            month = _integer_in_range(data.get('month', today.month), 1, 12)
            dow = _integer_in_range(data.get('day_of_week', today.weekday()), 0, 6)
            if month is None:
                return jsonify(success=False, error='invalid_month', message='month 必须是 1 至 12 的整数。'), 400
            if dow is None:
                return jsonify(success=False, error='invalid_day_of_week', message='星期必须是 0 至 6 的整数。'), 400
            result = get_forecast_service().predict_daily_visits(
                temperature, lag_temps=lags, month=month, dow=dow,
            )
            response = jsonify(success=True, prediction=result, scenario=True, available=False)
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "单日复核暂不可用", log=logger)


def api_v1_forecast_daily():
    """获取单日门诊预测（v1）"""
    return _api_forecast_daily()


def api_forecast_daily():
    """获取单日门诊预测（兼容）"""
    return api_v1_forecast_daily()


# ======================== 社区风险地图API ========================

def _api_community_risk_map_v2():
    """获取社区风险地图数据（改进版）"""
    try:
        from services.community_risk_service import get_community_service
        from services.community_risk_cache import (
            build_community_risk_cache_params,
            get_or_build_community_risk_result,
        )

        from services.reference_weather import validated_reference_weather

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(success=False, error='invalid_payload'), 400
        dates = [data[k] for k in ('analysis_date', 'target_date') if k in data]
        # 与预计算按同一自然日分桶，避免未指定日期的请求在跨日后复用昨日结果。
        target_date = parse_date(dates[0]) if dates else today_local()
        if dates and (target_date is None or any(value != target_date.isoformat() for value in dates)):
            return jsonify(success=False, error='invalid_target_date'), 400
        window_days = _integer_in_range(data.get('window_days', 30), 7, 120)
        if window_days is None:
            return jsonify(success=False, error='invalid_window_days'), 400
        if target_date.toordinal() <= window_days:
            return jsonify(success=False, error='invalid_target_date'), 400
        # 兼容旧版分类代码。任意文字不能出现在缓存、汇总或地图回显中。
        disease_filter = data.get('disease', '')
        if disease_filter in ('', 'all', '全部', None):
            disease_filter = ''
        elif disease_filter not in ('呼吸系统', '循环系统', '心血管系统', '消化系统',
                                    'respiratory', 'circulatory', 'cardiovascular', 'digestive', 'general'):
            return jsonify(success=False, error='invalid_disease'), 400

        community_service = get_community_service()
        city = data.get('city')
        recognized_city = _warning_service.reference_location(city)
        city = normalize_location_name(city) if recognized_city else ''

        # 客户端天气仅供测试注入。生产风险结论必须读取服务端规范缓存，
        # 避免客户端仅声明 data_source=QWeather 就伪造数据来源。
        allow_test_weather = bool(
            current_app.config.get('TESTING')
            and isinstance(data.get('weather'), dict)
        )
        if allow_test_weather:
            weather_data = dict(data['weather'])
        else:
            canonical_location = (
                current_app.config.get('QWEATHER_CANONICAL_LOCATION')
                or current_app.config.get('DEFAULT_LOCATION')
                or current_app.config.get('DEFAULT_CITY')
                or DEFAULT_CITY_LABEL
            )
            canonical_location = normalize_location_name(canonical_location)
            # 保留既有 city 缓存维度；天气来源固定走服务端规范地点。
            if not city:
                default_city = (
                    current_app.config.get('DEFAULT_CITY')
                    or DEFAULT_CITY_LABEL
                )
                city = normalize_location_name(default_city)
            try:
                weather_data, _ = get_weather_with_cache(canonical_location)
            except (ValueError, TypeError, RuntimeError, OSError):
                logger.warning("社区地图的公共气象点暂不可用")
                weather_data = {}

        rejected_mock = isinstance(weather_data, dict) and weather_data.get('is_mock') is True
        weather_data = validated_reference_weather(weather_data, utcnow())
        if rejected_mock:
            weather_data = {'is_mock': True}
        invalid_weather_response = _validate_qweather_for_risk(weather_data, 'community_risk_map_v2')
        screening_only = invalid_weather_response is not None or _is_anonymous_or_guest()
        signature_builder = getattr(community_service, 'get_ranking_input_signature', None)
        ranking_input_signature = signature_builder() if callable(signature_builder) else ''

        cache_params = build_community_risk_cache_params(
            analysis_date=target_date,
            window_days=window_days,
            disease_filter=disease_filter,
            city=city,
            weather_data=None if screening_only else weather_data,
            ranking_path='exploratory_only' if screening_only else 'auto',
            input_signature=ranking_input_signature,
        )

        def _build_result():
            if screening_only:
                screening_builder = getattr(
                    community_service,
                    'generate_exploratory_geospatial_screening',
                    None,
                )
                if not callable(screening_builder):
                    return None
                return screening_builder(
                    target_date=target_date,
                    window_days=window_days,
                    disease_filter=disease_filter,
                )
            return community_service.generate_community_risk_map(
                weather_data,
                target_date=target_date,
                window_days=window_days,
                disease_filter=disease_filter
            )

        result, cache_hit = get_or_build_community_risk_result(cache_params, _build_result)
        if result is None:
            if invalid_weather_response is not None:
                return invalid_weather_response
            return jsonify({
                'success': False,
                'error': 'community_risk_unavailable',
                'message': '社区分析暂时不可用，请稍后再试。',
            }), 503

        if _is_anonymous_or_guest() and result.get('ranking_mode') != 'exploratory_geospatial_screening':
            return jsonify(success=False, error='community_risk_unavailable'), 503
        metadata = result.get('ranking_metadata', {})
        macro = result.get('macro_weather', {})
        suggestions = []
        latest = validated_reference_weather(weather_data, utcnow())
        if result.get('ranking_mode') == 'exploratory_geospatial_screening':
            # 筛查缓存可跨气象时刻复用。单独复核当次公共点，不修改缓存或发布临床模型输出。
            fields = _public_weather_fields(latest)
            available = fields['temperature'] is not None and fields['observed_at'] is not None
            reference = {
                key: fields[key] for key in (
                    'temperature', 'temperature_unit', 'data_source', 'observed_at', 'observed_at_kind',
                )
            } if available else None
            metadata = dict(metadata, weather_context_available=available, current_reference=reference)
            macro = {
                'available': available, 'temperature': fields['temperature'] if available else None,
                'rr': None, 'rr_available': False, 'lag_temperatures_used': 0,
                'used_in_ranking': False, 'role': 'context_only' if available else 'unavailable',
            }
        elif (target_date == today_local() and is_qweather_production_ready(latest)
              and latest.get('observed_at') == result.get('action_observed_at')):
            suggestions = result.get('management_suggestions', [])
        response = jsonify({
            'success': True,
            'cache_hit': cache_hit,
            # 兼容旧客户端提交的 city，明确响应覆盖范围，绝不回显未知地点。
            'reference_location': DEFAULT_CITY_LABEL,
            'requested_city_ignored': 'city' in data and not recognized_city,
            'ranking_mode': result.get('ranking_mode'),
            'ranking_status': result.get('ranking_status'),
            'ranking_metadata': metadata,
            'map_data': result.get('map_data', {}),
            'rankings': result.get('rankings', []),
            'summary': result.get('summary', {}),
            'macro_weather': macro,
            'layers': result.get('layers', {}),
            'impact_likelihood_matrix': result.get('impact_likelihood_matrix', {}),
            'equity_stratification': result.get('equity_stratification', {}),
            'methodology': result.get('methodology', []),
            'management_suggestions': suggestions
        })
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "社区风险地图生成失败", log=logger)


@login_required
def api_v1_community_risk_map_v2():
    """获取社区风险地图数据（改进版v1）"""
    return _api_community_risk_map_v2()


def api_community_risk_map_v2():
    """获取社区风险地图数据（改进版兼容）"""
    return api_v1_community_risk_map_v2()


def _api_community_vulnerability(community_name):
    """获取单个社区脆弱性指数。

    匿名/游客：403 + 脱敏摘要（仅 name + vulnerability_level），禁止完整 profile。
    正式用户：返回完整画像。
    """
    try:
        from services.community_risk_service import get_community_service

        rich = _viewer_can_see_community_demographics()
        community_service = get_community_service(include_residents=rich)
        profile = community_service.get_community_profile(community_name)

        if profile:
            if not rich:
                # 禁止完整 profile；403 仅 name+level 摘要
                summary = _community_vulnerability_summary(
                    profile, community_name
                )
                return jsonify({
                    'success': False,
                    'error': 'login_required_for_community_profile',
                    'message': '登录后可查看完整社区画像',
                    'community': summary,
                }), 403
            response = jsonify(success=True, community=profile)
            response.headers['Cache-Control'] = 'private, no-store'
            return response
        else:
            return jsonify({'success': False, 'error': '社区未找到'})
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "社区脆弱性指数获取失败", log=logger)


def api_v1_community_vulnerability(community_name):
    """获取单个社区脆弱性指数（v1）"""
    return _api_community_vulnerability(community_name)


def api_community_vulnerability(community_name):
    """获取单个社区脆弱性指数（兼容）"""
    return api_v1_community_vulnerability(community_name)


def _api_community_list():
    """获取所有社区列表及脆弱性。

    匿名/游客：每条仅保留 name（及可选 vulnerability_level 粗粒度）；
    去掉 population、elderly_ratio、chronic_disease_ratio、vulnerability_index 精确值。
    正式登录用户：完整画像字段。
    """
    try:
        from services.community_risk_service import get_community_service

        rich = _viewer_can_see_community_demographics()
        community_service = get_community_service(include_residents=rich)
        communities = community_service.get_all_communities()

        if not rich:
            communities = [
                _redact_community_list_item(c) for c in communities
            ]

        response = jsonify(success=True, communities=communities)
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "社区列表获取失败", log=logger)


def api_v1_community_list():
    """获取所有社区列表及脆弱性（v1）"""
    return _api_community_list()


def api_community_list():
    """获取所有社区列表及脆弱性（兼容）"""
    return api_v1_community_list()


# ======================== 慢病风险预测API ========================

def _api_chronic_individual():
    """本人照护清单与可核实的人群温度情景。"""
    from services.chronic_guidance import chronic_api_response

    return chronic_api_response(population=False, fetch=get_weather_with_cache)


@login_required
def api_v1_chronic_individual():
    """个体慢病风险预测（v1）"""
    return _api_chronic_individual()


def api_chronic_individual():
    """个体慢病风险预测（兼容）"""
    return api_v1_chronic_individual()


def _api_chronic_population():
    """县级人群参考。没有分层依据时不报告年龄组或病种排名。"""
    from services.chronic_guidance import chronic_api_response

    return chronic_api_response(population=True, fetch=get_weather_with_cache)


def api_v1_chronic_population():
    """人群分层慢病风险预测（v1）"""
    return _api_chronic_population()


def api_chronic_population():
    """人群分层慢病风险预测（兼容）"""
    return api_v1_chronic_population()


# ======================== AI问答API ========================

def _api_ai_ask():
    """先给出本地紧急和用药核对提示，外部问答不参与分流。"""
    from services.ai_question_service import AIQuestionService, local_safety_answer
    from services.emergency_triage import triage_symptoms

    def reply(payload, code=200):
        result = jsonify(payload)
        result.headers['Cache-Control'] = 'private, no-store'
        return result, code

    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('question'), str):
            return reply(dict(success=False, error='invalid_input'), 400)
        raw = data['question'].strip()
        limit = current_app.config.get('AI_QUESTION_MAX_LENGTH', 800)
        # 不把截断后的问题发给问答服务，避免把句尾的风险线索或否定词剪掉。
        if not raw:
            return reply(dict(success=False, error='问题不能为空'))
        if len(raw) > limit:
            return reply(dict(success=False, error='问题过长，请只写一般天气问题。如有紧急表现，请立即拨打 120。'), 400)
        question = sanitize_input(raw, max_length=limit)
        if not question:
            return reply(dict(success=False, error='问题不能为空'))

        triage = triage_symptoms(question) if current_app.config.get('FEATURE_EMERGENCY_TRIAGE') else None
        if triage and triage.get('is_emergency'):
            guidance = '紧急时先拨打 120。可请身边的人协助联系当地乡镇卫生院或县医院，不要为等待回电延误呼救。'
            triage['actions'] = [*triage['actions'], guidance]
            triage['emergency_contacts'] = {'emergency_number': '120', 'local_clinic_guidance': guidance}
            # 站内提示只保留固定文案，不记录提问、关键词或诊断。写入失败也应立即显示行动。
            try:
                create_notification(
                    current_user.id, title='问答安全提醒', message=guidance,
                    level='danger', category='triage', meta={'emergency_number': '120'},
                )
            except Exception:
                db.session.rollback()
                logger.warning("站内提示暂不可用，已保留本地安全说明")
            return reply(dict(success=True, answer=' '.join(triage['actions']), triage=triage, local_guidance=True))

        # 过滤前后各核对一次，不把包含敏感内容的原始提问写入日志或回传。
        local = local_safety_answer(raw) or (local_safety_answer(question) if question != raw else None)
        if local:
            return reply(dict(success=True, answer=local, local_guidance=True))

        api_key = (current_app.config.get('SILICONFLOW_API_KEY') or '').strip()
        allowed_models = current_app.config.get('AI_ALLOWED_MODELS', []) or []
        if not api_key or not allowed_models:
            return reply({
                'success': False, 'error': 'ai_service_unavailable',
                'message': 'AI 服务当前未配置，请稍后再试。',
            }, 503)
        model = data.get('model')
        if model not in allowed_models:
            return reply(dict(success=False, error='模型不可用'))
        service = AIQuestionService(
            api_key, current_app.config.get('SILICONFLOW_API_BASE'), allowed_models,
            connect_timeout=current_app.config.get('AI_CONNECT_TIMEOUT', 8),
            read_timeout=current_app.config.get('AI_READ_TIMEOUT', 60),
            retries=current_app.config.get('AI_REQUEST_RETRIES', 1),
            max_tokens=current_app.config.get('AI_MAX_TOKENS', 800)
        )
        answer = service.ask(question, model)
        payload = {'success': True, 'answer': answer}
        if triage is not None:
            triage['emergency_fallback_hint'] = '如正出现紧急情况，请直接拨打 120。'
            payload['triage'] = triage
        return reply(payload)
    except API_EXCEPTIONS:
        logger.warning("问答服务未返回可用结果")
        return reply(dict(success=False, error='问答暂不可用。如有紧急表现，请立即拨打 120。'), 503)


@login_required
# 降低 AI 接口限流至按小时计（默认 30/小时），防止费用激增
# 可通过环境变量 RATE_LIMIT_AI 覆盖
def api_v1_ai_ask():
    """AI问答接口（v1）"""
    return _api_ai_ask()


def api_ai_ask():
    """AI问答接口（兼容）"""
    return api_v1_ai_ask()


def _api_chronic_rules_version():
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


def api_v1_chronic_rules_version():
    """获取慢病规则库版本（v1）"""
    return _api_chronic_rules_version()


def api_chronic_rules_version():
    """获取慢病规则库版本（兼容）"""
    return api_v1_chronic_rules_version()


# ======================== 综合预警API ========================

_CAP_SEVERITY_ORDER = {
    'Extreme': 4,
    'Severe': 3,
    'Moderate': 2,
    'Minor': 1,
}


def _warning_cap_severity(warning):
    """仅接受预警原文的 CAP 严重度。颜色、站内等级或旧投递均不得补算。"""
    if not isinstance(warning, dict) or warning.get('phase') != 'active':
        return None
    severity = warning.get('severity')
    provenance = warning.get('cap_provenance') or {}
    if provenance.get('severity_source') != 'upstream_cap':
        return None
    return severity if severity in _CAP_SEVERITY_ORDER else None


def _comprehensive_estimates(forecast, today, meta):
    """只读同一批七日天气的暴露分和逐日信号。门诊估计只在单独的授权界面展示。"""
    from services.forecast_cards import build_forecast_cards
    from services.forecast_service import get_forecast_service, role_cards

    estimates, _ = get_forecast_service().generate_7day_forecast(
        forecast, start_date=today, context={'forecast_meta': meta},
    )
    cards = build_forecast_cards(forecast, estimates, today)
    if len(cards) != 7 or not all(row['risk_available'] for row in cards):
        return None
    # 重建白名单，并从原始日预报生成行动文字，不把任意返回值或调试信息透传给旧端。
    days = [{
        'date': row['full_date'], 'low': entry['temperature_min'], 'high': entry['temperature_max'],
        'exposure_score': row['risk_score'], 'level': row['risk_level'], 'signals': row['signals'],
    } for row, entry in zip(cards, forecast)]
    return {
        'weather_available': True, 'clinical_available': False, 'scope': 'weather_exposure',
        'forecast_period': {'start': days[0]['date'], 'end': days[-1]['date']},
        'high_exposure_days': sum(row['level'] == 'high' for row in days),
        'weather_attention_dates': [row['date'] for row in days if row['signals']],
        'source': meta['source'], 'update_time': meta['update_time'],
        'update_time_kind': meta['update_time_kind'], 'days': days, 'role_action_cards': role_cards(days),
    }


def _exclude_superseded_start(summary):
    """保留原批次七天温度作对照，清除旧首日及依赖它的次日变幅对建议和全周统计的影响。"""
    from services.forecast_service import role_cards

    days = list(summary['days'])
    days[0] = dict(days[0], exposure_score=None, level=None, signals=[],
                   range_status='superseded', exposure_status='superseded')
    days[1] = dict(days[1], exposure_score=None, level=None, exposure_status='previous_day_superseded')
    return dict(summary, days=days, high_exposure_days=None, first_day_superseded=True,
                weather_attention_dates=[row['date'] for row in days[1:] if row['signals']],
                role_action_cards=role_cards(days[1:]))


def _alert_forecast(point):
    """优先完整一周。若只有较短的已核实批次，保留可用的单日和准备信息。"""
    best = ([], {}, None)
    for source, fetch in (('QWeather', get_qweather_forecast_with_cache),
                          ('Open-Meteo', get_openmeteo_forecast_with_cache)):
        try:
            rows, _, meta = fetch(DEFAULT_CITY_LABEL, days=7)
            valid = verified_forecast(rows, meta, point, utcnow(), limit=7, source=source)
            if len(valid) > len(best[0]):
                best = (rows, meta, source)
                if len(valid) == 7:
                    break
        except Exception:
            db.session.rollback()
            logger.warning("综合预警日预报暂不可用，source=%s", source)
    return best


def _api_comprehensive_alert():
    """当前天气、日预报和官方消息分别核验。家庭能读取每一条有效信息。"""
    from core.heat_inputs import LOCAL, parse_stamp
    from services.reference_weather import validated_reference_weather

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, error='invalid_payload'), 400
    city = data.get('city')
    if city is None or city == '':
        city = get_user_location_value()
    if not isinstance(city, str) or not city.strip() or len(city) > 100:
        return jsonify(success=False, error='invalid_city'), 400
    city = city.strip()
    in_area = _warning_service.reference_location(city)
    point = current_app.config.get('QWEATHER_CANONICAL_LOCATION') or current_app.config.get('DEFAULT_LOCATION')
    raw, forecast, meta, source, summary, previous = None, [], {}, None, None, None
    today = today_local()
    if in_area:
        try:
            raw, _ = get_weather_with_cache(DEFAULT_CITY_LABEL)
            raw = at_weather_read(raw, utcnow())
        except Exception:
            raw = None
            db.session.rollback()
            logger.warning("综合预警实况暂不可用")
        forecast, meta, source = _alert_forecast(point)
        previous = resolve_daily(raw, (forecast, meta), point, utcnow(), source=source, allow_model=True)
        if len(forecast) == 7:
            try:
                summary = _comprehensive_estimates(forecast, today, meta)
            except Exception:
                db.session.rollback()
                logger.warning("综合预警的七日暴露对照暂不可用")

    # 最后读取快照，防止计算期间过期、撤销或换日。
    snapshot = _warning_service.reference_snapshot(city, clock=utcnow)
    active = [row for row in snapshot['warnings'] if row['phase'] == 'active']
    upcoming = [row for row in snapshot['warnings'] if row['phase'] == 'upcoming']
    highest = max((_warning_cap_severity(row) for row in active),
                  key=lambda key: _CAP_SEVERITY_ORDER.get(key, 0), default=None)
    now = utcnow()
    local_day = now.astimezone(LOCAL).date()
    try:
        clean = validated_reference_weather(raw, now) if in_area else {}
    except Exception:
        clean = {}
        logger.warning("综合预警的当前天气字段无法核实")
    fields = _public_weather_fields(clean) if clean else {}
    stamp = parse_stamp(fields.get('observed_at'))
    # 午夜前的实况不作为新一天的天气信号。
    observation = fields if (stamp and stamp.astimezone(LOCAL).date() == local_day
                             and fields.get('temperature') is not None) else None
    decision = resolve_daily(raw if clean else None, (forecast, meta), point, now, source=source,
                             allow_model=True, previous=previous)
    daily, daily_source = decision.daily, decision.source
    conflict = decision.conflict
    if decision.days != 7 or today != local_day or conflict:
        summary = None
    elif summary and decision.superseded_first:
        summary = _exclude_superseded_start(summary)
    # 最高和最低可由不同来源触发。按提示记录，不能把实况也归给备用日预报。
    from core.heat_inputs import HOT_DAY_C, COLD_DAY_C
    evidence = []
    if observation:
        evidence.append((observation['data_source'], observation['temperature'], observation['temperature']))
    if daily:
        evidence.append((daily_source, daily[0], daily[1]))
    signal_sources = {}
    for key, matches in (('heat', [src for src, _, hi in evidence if hi >= HOT_DAY_C]),
                         ('cold', [src for src, lo, _ in evidence if lo <= COLD_DAY_C])):
        if matches:
            signal_sources[key] = list(dict.fromkeys(matches))
    sources = {src for src, _, _ in evidence}
    signals = list(signal_sources)
    preparation = (forecast_preparation(forecast, meta, point, now, source=source,
                                        include_today=not decision.superseded_first)
                   if decision.days >= 3 and not conflict else None)
    if observation:
        # 当前天气不重复给出另一版日预报，避免旧端同时出现两个互相冲突的极值。
        observation = {k: v for k, v in observation.items()
                       if not k.startswith('temperature_range_') and k not in ('temperature_min', 'temperature_max')}
    # 仅活动中的明确严重程度能点亮旧端的颜色。七日分和临床复核都不映射成当下的预警。
    gate = apply_cap_idempotent_gate(base_tier=None, cap_severity=highest)
    tier_to_level = {4: ('red', '红色'), 3: ('orange', '橙色'), 2: ('yellow', '黄色'), 1: ('blue', '蓝色')}
    level, label = tier_to_level.get(gate['final_tier'], (None, None))
    if label:
        text = '站内行动等级 · ' + label
    elif active:
        text = '有已生效的官方预警，请查看原文'
    elif upcoming:
        text = '有尚未生效的官方预警，请核对时间'
    elif snapshot['changes']:
        text = '收到预警撤销通知，请核对最新发布'
    elif signals:
        text = '请核对当天冷热提示与出行时段'
    elif summary and decision.superseded_first:
        text = '今天的日预报已有订正，请单独核对。其余日期可查看原批次预报。'
    elif summary:
        text = '可查看七日天气和出行安排'
    else:
        text = '站内行动等级暂不可用'
    has_official = snapshot['status'] != 'unavailable'
    usable = bool(has_official or observation or daily or summary)
    problem = ('location_out_of_scope' if not in_area else 'conflicting_forecast' if conflict else
               'estimate_unavailable' if decision.days == 7 else
               'forecast_data_incomplete' if evidence else 'weather_unavailable')
    roles = (summary or {}).get('role_action_cards', {})
    response = {
        'success': usable,
        'partial': usable and not (summary and has_official and observation and not decision.superseded_first),
        'estimate_status': 'weather_reference_only' if summary else problem,
        'clinical_available': False,
        'official_snapshot': snapshot,
        'weather_actions': {
            'signals': signals, 'is_official': False, 'range_conflict': conflict,
            'source': 'mixed' if len(sources) > 1 else next(iter(sources), None),
            'range_revision': decision.revision, 'signal_sources': signal_sources,
            'location': snapshot['location'],
            'daily_range': {'min': daily[0], 'max': daily[1], 'updated_at': daily[2].isoformat(),
                            'date': local_day.isoformat(), 'source': daily_source,
                            'time_kind': 'retrieved' if daily_source == 'Open-Meteo' else 'provider'} if daily else None,
            'preparation': preparation[2] if preparation else None,
            'preparation_source': source if preparation else None,
        },
        'alert': {
            'level': level, 'text': text, 'is_official': False, 'basis': 'active_cap_severity' if label else None,
            'rr': None, 'extreme_events': [], 'cap_gate': gate,
            'official_warnings': active, 'upcoming_warnings': upcoming, 'warning_changes': snapshot['changes'],
        },
        'current_weather': observation, 'forecast_summary': summary or {},
        'community_summary': {}, 'top_risk_communities': [],
        'recommendations': [row['action'] for row in roles.get('resident', [])],
    }
    if not usable:
        response.update(error=problem, message='暂时无法核实该地点的天气与预警，请查看当地最新发布。')
    result = jsonify(response)
    result.headers['Cache-Control'] = 'private, no-store'
    return result, 200 if usable else 503


def api_v1_comprehensive_alert():
    """获取综合健康预警（v1）"""
    return _api_comprehensive_alert()


def api_comprehensive_alert():
    """获取综合健康预警（兼容）"""
    return api_v1_comprehensive_alert()


def _api_usage_event():
    """Write pilot usage event (server-side validation, CSRF-protected)."""
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({'success': False, 'error': 'invalid_payload'}), 400
        event_type = sanitize_input(payload.get('event_type'), max_length=50) or ''
        if event_type not in CLIENT_EVENT_TYPES:
            return jsonify({'success': False, 'error': 'invalid event_type'}), 400

        pair_id = payload.get('pair_id')
        member_id = payload.get('member_id')
        meta_value = payload.get('meta')
        if meta_value is not None and not isinstance(meta_value, (dict, list)):
            return jsonify({'success': False, 'error': 'invalid_meta'}), 400
        meta = meta_value
        if meta is not None:
            try:
                meta_json = json.dumps(meta, ensure_ascii=False)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'invalid_meta'}), 400
            if len(meta_json) > EVENT_META_MAX_CHARS:
                return jsonify({'success': False, 'error': 'meta_too_large'}), 400

        resolved_pair_id = None
        pair = None
        if pair_id is not None:
            try:
                pair_id_int = _parse_positive_event_id(
                    pair_id,
                    'invalid_pair_id',
                )
            except ValueError:
                return jsonify({'success': False, 'error': 'invalid_pair_id'}), 400
            q = Pair.query.filter_by(id=pair_id_int, status='active')
            if getattr(current_user, 'role', None) != 'admin':
                q = q.filter_by(caregiver_id=current_user.id)
            pair = q.first()
            if not pair:
                return jsonify({'success': False, 'error': 'pair_not_found'}), 404
            resolved_pair_id = pair.id

        resolved_member_id = None
        member = None
        if member_id is not None:
            try:
                member_id_int = _parse_positive_event_id(
                    member_id,
                    'invalid_member_id',
                )
            except ValueError:
                return jsonify({'success': False, 'error': 'invalid_member_id'}), 400
            member = FamilyMember.query.filter_by(
                id=member_id_int,
                user_id=current_user.id,
            ).first()
            if not member:
                return jsonify({'success': False, 'error': 'member_not_found'}), 404
            resolved_member_id = member.id

        if pair and member and pair.member_id != member.id:
            return jsonify({'success': False, 'error': 'member_pair_mismatch'}), 400

        event = log_usage_event(
            event_type,
            user_id=current_user.id,
            pair_id=resolved_pair_id,
            member_id=resolved_member_id,
            source='web',
            meta=meta,
        )
        if event is None:
            return jsonify({'success': False, 'error': 'event_write_failed'}), 503
        return jsonify({'success': True})
    except INPUT_EXCEPTIONS as exc:
        return handle_api_exception(exc, "usage event 参数错误", log=logger, status_code=400)
    except SERVICE_EXCEPTIONS as exc:
        return handle_api_exception(exc, "usage event 写入失败", log=logger)
