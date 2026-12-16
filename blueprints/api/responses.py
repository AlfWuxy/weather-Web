"""Web 风险接口的天气准入和错误约定。"""
import logging

from flask import jsonify

from core.weather import is_qweather_online_weather, weather_source_label

# 沿用既有日志分类，历史与新版本可使用同一套查询。
logger = logging.getLogger('services.api_service')

INPUT_EXCEPTIONS = (ValueError, KeyError, TypeError)
SERVICE_EXCEPTIONS = (RuntimeError, OSError)
API_EXCEPTIONS = INPUT_EXCEPTIONS + SERVICE_EXCEPTIONS


def validate_risk_weather(weather_data, context):
    """线上风险计算只接受有效和风实况，保留无数据时的 503 回包。"""
    if is_qweather_online_weather(weather_data):
        return None
    source = weather_source_label(weather_data)
    is_mock = weather_data.get('is_mock') if isinstance(weather_data, dict) else None
    logger.warning("%s rejected non-QWeather weather data: source=%s is_mock=%s", context, source, is_mock)
    return jsonify({
        'success': False,
        'error': 'weather_unavailable',
        'message': '天气正在更新，风险等级暂不显示，请稍后再试。',
        'weather_source': source or 'unknown',
        'is_mock': bool(is_mock) if isinstance(weather_data, dict) else None,
    }), 503
