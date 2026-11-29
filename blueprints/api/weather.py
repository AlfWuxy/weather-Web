"""实况、预报和综合预警的 Web 接口。"""
from flask import current_app, jsonify, request
from flask_login import current_user, login_required
from core.constants import DEFAULT_CITY_LABEL
from core.security import rate_limit_key
from core.time_utils import now_local, today_local
from core.weather import (
    ensure_user_location_valid,
    get_qweather_forecast_with_cache,
    get_weather_fetcher,
    get_weather_with_cache,
    normalize_location_name,
    weather_source_label,
)
from core.extensions import limiter
from utils.error_handlers import handle_api_exception
from utils.validators import sanitize_input
from .responses import API_EXCEPTIONS, logger, validate_risk_weather


@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_WEATHER', '120 per minute'), key_func=rate_limit_key)
def current_weather():
    """获取当前天气（调用实时API）"""
    location = sanitize_input(request.args.get('location', '都昌'), max_length=100)
    location = normalize_location_name(location)

    # 使用带缓存的天气获取函数
    weather_data, from_cache = get_weather_with_cache(location)

    if weather_data:
        return jsonify({
            'success': True,
            'data': {
                'temperature': weather_data.get('temperature'),
                'temperature_max': weather_data.get('temperature_max'),
                'temperature_min': weather_data.get('temperature_min'),
                'humidity': weather_data.get('humidity'),
                'pressure': weather_data.get('pressure'),
                'condition': weather_data.get('weather_condition'),
                'wind_speed': weather_data.get('wind_speed'),
                'aqi': weather_data.get('aqi'),
                'pm25': weather_data.get('pm25'),
                'is_mock': weather_data.get('is_mock', False),
                'data_source': weather_source_label(weather_data),
                'from_cache': from_cache
            }
        })

    return jsonify({'success': False, 'message': '暂无天气数据'})


@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_WEATHER', '120 per minute'), key_func=rate_limit_key)
def weather_nowcast():
    """获取未来小时级降水时间轴（短临预报）"""
    location = sanitize_input(request.args.get('location'), max_length=100)
    if location:
        location = normalize_location_name(location)
    else:
        location = ensure_user_location_valid()

    try:
        hours = int(request.args.get('hours', 6))
    except Exception:
        hours = 6
    hours = max(1, min(hours, 24))

    weather_service = get_weather_fetcher()
    if weather_service is None or not hasattr(weather_service, 'get_short_term_nowcast'):
        return jsonify({'success': False, 'message': '短临服务未启用', 'data': {'available': False, 'timeline': []}})

    try:
        nowcast = weather_service.get_short_term_nowcast(location, hours=hours)
    except (ValueError, TypeError, RuntimeError, OSError) as exc:
        logger.warning("Nowcast fetch failed: %s", exc)
        nowcast = {'available': False, 'timeline': [], 'reason': 'fetch_failed'}

    return jsonify({'success': True, 'data': nowcast})


@login_required
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_FORECAST', '60 per minute'), key_func=rate_limit_key)
def forecast_7day():
    """获取未来7天健康预测"""
    try:
        from services.forecast_service import get_forecast_service

        forecast_service = get_forecast_service()

        data = request.get_json() or {}
        forecast_context = {}
        forecast_start_date = None

        # 获取天气预报温度
        if 'forecast_temps' in data and data['forecast_temps']:
            forecast_temps = data['forecast_temps']
            # 验证并转换温度数据
            try:
                if not isinstance(forecast_temps, list):
                    raise TypeError('forecast_temps must be a list')
                forecast_temps = [float(t) for t in forecast_temps]
            except (TypeError, ValueError):
                return jsonify({
                    'success': False,
                    'error': 'invalid_forecast_temps',
                    'message': 'forecast_temps 必须是 7 个数字'
                }), 400
            if len(forecast_temps) != 7:
                return jsonify({
                    'success': False,
                    'error': 'invalid_forecast_temps_length',
                    'message': 'forecast_temps 必须提供完整 7 天'
                }), 400
        else:
            # 页面默认链路只使用和风 7 日预报，避免融合或 mock 数据影响风险判断。
            city = sanitize_input(data.get('city'), max_length=100)
            if city:
                city = normalize_location_name(city)
            else:
                city = ensure_user_location_valid()
            try:
                weather_forecast, _, forecast_meta = get_qweather_forecast_with_cache(city, days=7)
                # 当前空气质量作为复合暴露的背景场（小时级无稳定AQI预报时）
                current_weather, _ = get_weather_with_cache(city)
                invalid_weather_response = validate_risk_weather(current_weather, 'forecast_7day')
                if invalid_weather_response:
                    return invalid_weather_response
                forecast_context = {
                    'aqi': current_weather.get('aqi'),
                    'pm25': current_weather.get('pm25')
                }
                forecast_temps = [f for f in weather_forecast if isinstance(f, dict)]
                forecast_start_date = today_local()
            except (ValueError, TypeError, RuntimeError, OSError) as exc:
                logger.warning("Forecast cache unavailable: %s", exc)
                return jsonify({
                    'success': False,
                    'error': 'forecast_unavailable',
                    'message': '天气预报暂不可用，请稍后重试'
                }), 503
            if len(forecast_temps) != 7:
                logger.warning(
                    "QWeather forecast data incomplete for city=%s, count=%s, meta=%s",
                    city,
                    len(forecast_temps),
                    forecast_meta,
                )
                return jsonify({
                    'success': False,
                    'error': 'forecast_data_incomplete',
                    'message': '和风天气预报数据不完整，暂无法生成7天预测'
                }), 503

        # 生成7天预测
        forecasts, summary = forecast_service.generate_7day_forecast(
            forecast_temps,
            start_date=forecast_start_date,
            context=forecast_context
        )

        return jsonify({
            'success': True,
            'forecasts': forecasts,
            'summary': summary,
            'data_source': 'QWeather' if forecast_start_date else 'provided_forecast_temps'
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "7天预测失败", log=logger)


@login_required
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_FORECAST', '60 per minute'), key_func=rate_limit_key)
def forecast_daily():
    """获取单日门诊预测"""
    try:
        from services.forecast_service import get_forecast_service

        forecast_service = get_forecast_service()
        data = request.get_json() or {}

        temperature = data.get('temperature', 20)
        lag_temps = data.get('lag_temperatures')
        month = data.get('month', now_local().month)
        dow = data.get('day_of_week', now_local().weekday())

        result = forecast_service.predict_daily_visits(
            temperature,
            lag_temps=lag_temps,
            month=month,
            dow=dow
        )

        return jsonify({
            'success': True,
            'prediction': result
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "单日门诊预测失败", log=logger)


@login_required
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_FORECAST', '60 per minute'), key_func=rate_limit_key)
def comprehensive_alert():
    """获取综合健康预警"""
    from core.community_access import patient_community_scope
    community_scope = patient_community_scope()
    if community_scope == ():
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    try:
        from services.dlnm_risk_service import get_dlnm_service
        from services.forecast_service import get_forecast_service
        from services.community_risk_service import get_community_service

        dlnm = get_dlnm_service()
        forecast_service = get_forecast_service()
        community_service = get_community_service()

        data = request.get_json() or {}
        city = sanitize_input(data.get('city'), max_length=100)
        if city:
            city = normalize_location_name(city)
        elif current_user.is_authenticated:
            city = ensure_user_location_valid()
        else:
            city = current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL

        # 获取当前天气
        current_weather, _ = get_weather_with_cache(city)
        invalid_weather_response = validate_risk_weather(current_weather, 'comprehensive_alert')
        if invalid_weather_response:
            return invalid_weather_response
        temperature = current_weather.get('temperature', 20)

        # 计算当前风险
        rr, _ = dlnm.calculate_rr(temperature)
        extreme_events = dlnm.identify_extreme_weather_events(temperature)

        # 获取7天预报：综合预警只使用和风天气，避免 mock 或融合缓存抬高风险。
        weather_forecast, _, forecast_meta = get_qweather_forecast_with_cache(city, days=7)
        forecast_temps = [f for f in weather_forecast if isinstance(f, dict)]
        if len(forecast_temps) != 7:
            logger.warning(
                "综合预警和风7日预报不可用: city=%s count=%s meta=%s",
                city,
                len(forecast_temps),
                forecast_meta,
            )
            return jsonify({
                'success': False,
                'error': 'forecast_data_incomplete',
                'message': '和风天气预报数据不完整，暂无法生成综合预警'
            }), 503
        forecasts, summary = forecast_service.generate_7day_forecast(
            forecast_temps,
            start_date=today_local(),
            context={
                'aqi': current_weather.get('aqi'),
                'pm25': current_weather.get('pm25'),
            },
        )

        # 社区风险
        community_result = community_service.generate_community_risk_map(
            current_weather,
            **({'community_scope': community_scope} if community_scope is not None else {})
        )

        # 综合预警级别（蓝/黄/橙/红）
        if rr >= 1.4 or summary['high_risk_days'] >= 3:
            alert_level = 'red'
            alert_text = '红色预警'
        elif rr >= 1.25 or summary['high_risk_days'] >= 2:
            alert_level = 'orange'
            alert_text = '橙色预警'
        elif rr >= 1.1 or summary['high_risk_days'] >= 1:
            alert_level = 'yellow'
            alert_text = '黄色预警'
        else:
            alert_level = 'blue'
            alert_text = '蓝色预警'

        return jsonify({
            'success': True,
            'alert': {
                'level': alert_level,
                'text': alert_text,
                'rr': round(rr, 3),
                'extreme_events': extreme_events
            },
            'current_weather': current_weather,
            'forecast_summary': summary,
            'community_summary': community_result['summary'],
            'top_risk_communities': community_result['rankings'][:3],
            'recommendations': summary['recommendations']
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "综合预警生成失败", log=logger)
