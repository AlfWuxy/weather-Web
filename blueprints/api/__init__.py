"""注册 Web API 的正式及历史 URL，端点名继续供 url_for 和限流使用。"""
from flask import Blueprint

from . import ai, community, events, prediction, weather

bp = Blueprint('api', __name__)


def _versioned(path, view, *, methods=('GET',)):
    name = view.__name__
    bp.add_url_rule('/api/v1' + path, endpoint='api_v1_' + name, view_func=view, methods=methods)

    # 旧路径进入已装饰的正式视图，保留登录跳转与 Flask-Limiter 的调用顺序。
    def legacy(**values):
        return view(**values)

    legacy.__name__ = legacy.__qualname__ = 'api_' + name
    bp.add_url_rule('/api' + path, endpoint=legacy.__name__, view_func=legacy, methods=methods)


_versioned('/weather/current', weather.current_weather)
_versioned('/weather/nowcast', weather.weather_nowcast)
_versioned('/community/risk-map', community.community_risk_map)
_versioned('/statistics/disease-weather', community.disease_weather_stats)
_versioned('/ml/predict', prediction.ml_predict, methods=['POST'])
_versioned('/ml/predict-community', prediction.ml_predict_community, methods=['POST'])
_versioned('/ml/status', prediction.ml_status)
_versioned('/dlnm/risk', prediction.dlnm_risk, methods=['POST'])
_versioned('/dlnm/summary', prediction.dlnm_summary)
_versioned('/forecast/7day', weather.forecast_7day, methods=['POST'])
_versioned('/forecast/daily', weather.forecast_daily, methods=['POST'])
_versioned('/community/risk-map-v2', community.community_risk_map_v2, methods=['POST'])
_versioned('/community/vulnerability/<community_name>', community.community_vulnerability)
_versioned('/community/list', community.community_list)
_versioned('/chronic/individual', prediction.chronic_individual, methods=['POST'])
_versioned('/chronic/population', prediction.chronic_population, methods=['POST'])
_versioned('/ai/ask', ai.ai_ask, methods=['POST'])
_versioned('/chronic/rules-version', prediction.chronic_rules_version)
_versioned('/alert/comprehensive', weather.comprehensive_alert, methods=['POST'])
bp.add_url_rule('/api/v1/events', endpoint='api_v1_events', view_func=events.usage_event, methods=['POST'])
