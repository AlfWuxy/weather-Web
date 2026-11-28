"""社区风险地图、档案与公开统计接口。"""
from flask import jsonify, request
from flask_login import login_required
from core.weather import (
    ensure_user_location_valid,
    get_weather_with_cache,
    normalize_location_name,
)
from core.db_models import Community
from utils.parsers import parse_date, parse_int
from utils.error_handlers import handle_api_exception
from utils.validators import sanitize_input
from .responses import API_EXCEPTIONS, logger, validate_risk_weather


def community_risk_map():
    """获取社区风险地图数据"""
    communities = Community.query.all()
    data = []

    for community in communities:
        data.append({
            'name': community.name,
            'latitude': community.latitude,
            'longitude': community.longitude,
            'risk_level': community.risk_level,
            'vulnerability_index': community.vulnerability_index,
            'population': community.population
        })

    return jsonify({'success': True, 'data': data})


def disease_weather_stats():
    """疾病与天气相关性统计"""
    # 这里应该实现复杂的统计分析
    return jsonify({'success': True, 'data': {}})


@login_required
def community_risk_map_v2():
    """获取社区风险地图数据（改进版）"""
    from core.community_access import patient_community_scope
    community_scope = patient_community_scope()
    if community_scope == ():
        return jsonify({'success': False, 'error': 'forbidden'}), 403
    try:
        from services.community_risk_service import get_community_service
        from services.community_risk_cache import (
            build_community_risk_cache_params,
            get_or_build_community_risk_result,
        )

        data = request.get_json() or {}
        target_date = parse_date(data.get('analysis_date')) or parse_date(data.get('target_date'))
        window_days = parse_int(data.get('window_days'))
        disease_filter = sanitize_input(data.get('disease'), max_length=100)

        city = sanitize_input(data.get('city'), max_length=100)
        city = normalize_location_name(city) if city else ''

        # 获取天气数据
        if 'weather' in data and isinstance(data['weather'], dict):
            weather_data = data['weather']
            # 确保有必要的字段
            if 'temperature' not in weather_data:
                weather_data['temperature'] = 20
        else:
            if not city:
                city = ensure_user_location_valid()
            try:
                weather_data, _ = get_weather_with_cache(city)
            except (ValueError, TypeError, RuntimeError, OSError) as exc:
                logger.warning("Community risk map weather fallback: %s", exc)
                weather_data = {'temperature': 20, 'humidity': 60, 'aqi': 50}

        invalid_weather_response = validate_risk_weather(weather_data, 'community_risk_map_v2')
        if invalid_weather_response:
            return invalid_weather_response

        cache_params = build_community_risk_cache_params(
            analysis_date=target_date,
            window_days=window_days,
            disease_filter=disease_filter,
            city=city,
            weather_data=weather_data,
            community_scope=community_scope,
        )

        def _build_result():
            return get_community_service().generate_community_risk_map(
                weather_data,
                target_date=target_date,
                window_days=cache_params['window_days'],
                disease_filter=cache_params['disease_filter'],
                **({'community_scope': community_scope} if community_scope is not None else {})
            )

        result, cache_hit = get_or_build_community_risk_result(cache_params, _build_result)

        return jsonify({
            'success': True,
            'cache_hit': cache_hit,
            'map_data': result.get('map_data', {}),
            'rankings': result.get('rankings', []),
            'summary': result.get('summary', {}),
            'macro_weather': result.get('macro_weather', {}),
            'layers': result.get('layers', {}),
            'impact_likelihood_matrix': result.get('impact_likelihood_matrix', {}),
            'equity_stratification': result.get('equity_stratification', {}),
            'methodology': result.get('methodology', []),
            'management_suggestions': result.get('management_suggestions', [])
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "社区风险地图生成失败", log=logger)


def community_vulnerability(community_name):
    """获取单个社区脆弱性指数"""
    try:
        from services.community_risk_service import get_community_service

        community_service = get_community_service()
        profile = community_service.get_community_profile(community_name)

        if profile:
            return jsonify({
                'success': True,
                'community': profile
            })
        else:
            return jsonify({'success': False, 'error': '社区未找到'})
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "社区脆弱性指数获取失败", log=logger)


def community_list():
    """获取所有社区列表及脆弱性"""
    try:
        from services.community_risk_service import get_community_service

        community_service = get_community_service()
        communities = community_service.get_all_communities()

        return jsonify({
            'success': True,
            'communities': communities
        })
    except API_EXCEPTIONS as exc:
        return handle_api_exception(exc, "社区列表获取失败", log=logger)
