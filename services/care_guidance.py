"""照护页面与定时任务共用的热风险计算入口与行动建议。"""
import logging

from core.weather import get_consecutive_hot_days, get_weather_with_cache, is_qweather_online_weather
from services.heat_action_service import HeatActionService, heat_level_from_score
from utils.parsers import parse_finite_number

logger = logging.getLogger(__name__)

HEAT_RISK_LABELS = {
    'low': '低风险',
    'medium': '中风险',
    'high': '高风险',
    'extreme': '极高'
}

_REQUIRED_HEAT_WEATHER_FIELDS = (
    'temperature',
    'temperature_max',
    'temperature_min',
    'humidity',
)
WEATHER_WAITING_LABEL = '天气更新中'


_RISK_VALUE_BY_LABEL = {label: rank for rank, label in enumerate(HEAT_RISK_LABELS.values(), start=1)}


def risk_level_value(label):
    return _RISK_VALUE_BY_LABEL.get(label, 0)


def personal_heat_levels(heat_result):
    if not heat_result or heat_result.get('risk_score') is None:
        return {}
    score = heat_result['risk_score']
    return {adjustment: HEAT_RISK_LABELS[heat_level_from_score(score, adjustment)]
            for adjustment in (-0.1, 0, 0.1)}


def action_plan(risk_label):
    if risk_label == '极高':
        return [
            {'id': 'stay_cool', 'title': '留在有降温条件的室内', 'detail': '尽量避免外出，保持室内通风降温。'},
            {'id': 'contact_now', 'title': '立即联系照护人/邻里', 'detail': '提前告知今日风险与行动安排。'},
            {'id': 'cooling_center', 'title': '条件不足时优先去避暑点', 'detail': '优先选择就近、开放的避暑场所。'}
        ]
    if risk_label == '高风险':
        return [
            {'id': 'stay_indoor', 'title': '尽量待在阴凉通风处', 'detail': '避开正午高温时段外出。'},
            {'id': 'hydrate', 'title': '少量多次补水', 'detail': '身边备好水或淡盐饮品。'},
            {'id': 'check_in', 'title': '安排每日确认', 'detail': '与家人/邻里保持联系。'}
        ]
    if risk_label == '中风险':
        return [
            {'id': 'avoid_sun', 'title': '减少连续暴晒', 'detail': '户外活动分段进行。'},
            {'id': 'cooling', 'title': '准备降温物品', 'detail': '风扇、湿毛巾或遮阳物品。'},
            {'id': 'watch_signs', 'title': '关注体感变化', 'detail': '感到不适及时休息。'}
        ]
    return [
        {'id': 'water', 'title': '规律补水', 'detail': '保持日常饮水习惯。'},
        {'id': 'ventilate', 'title': '室内通风', 'detail': '早晚开窗换气。'},
        {'id': 'shade', 'title': '适度遮阳', 'detail': '外出注意遮阳防晒。'}
    ]


_ACTION_PLAN_CODES = tuple(
    frozenset(item['id'] for item in action_plan(label)) for label in HEAT_RISK_LABELS.values()
)


def valid_action_selection(codes: list[str]) -> bool:
    """天气可能在提交时变档，所选各项只需同属一张清单且互不重复。"""
    selected = set(codes)
    return len(selected) == len(codes) and any(selected <= plan for plan in _ACTION_PLAN_CODES)


def validate_action_weather(weather_data):
    """仅允许字段完整的真实和风天气写入风险与行动状态。"""
    if not isinstance(weather_data, dict) or not weather_data:
        return {
            'valid': False,
            'reason': 'weather_unavailable',
            'weather_source': 'unknown',
            'missing_fields': list(_REQUIRED_HEAT_WEATHER_FIELDS),
        }

    source = str(
        weather_data.get('data_source') or weather_data.get('source') or 'unknown'
    ).strip()
    if weather_data.get('is_mock') or weather_data.get('is_demo'):
        return {
            'valid': False,
            'reason': 'mock_weather',
            'weather_source': source,
            'missing_fields': [],
        }
    if source != 'QWeather':
        return {
            'valid': False,
            'reason': 'untrusted_weather_source',
            'weather_source': source,
            'missing_fields': [],
        }

    missing_fields = [
        field for field in _REQUIRED_HEAT_WEATHER_FIELDS
        if parse_finite_number(weather_data.get(field)) is None
    ]

    if missing_fields:
        return {
            'valid': False,
            'reason': 'incomplete_weather',
            'weather_source': source,
            'missing_fields': missing_fields,
        }
    if not is_qweather_online_weather(weather_data):
        return {
            'valid': False,
            'reason': 'untrusted_weather_source',
            'weather_source': source,
            'missing_fields': [],
        }
    return {
        'valid': True,
        'reason': None,
        'weather_source': source,
        'missing_fields': [],
    }


def heat_weather_available(weather_data):
    return validate_action_weather(weather_data)['valid']


def assess_heat_weather(location, weather_data, target_date=None):
    """按页面采用的已验证天气和连续热日生成结果与显示等级。"""
    hot_days = get_consecutive_hot_days(
        location, target_date=target_date, today_max=weather_data.get('temperature_max')
    )
    result = HeatActionService().calculate_heat_risk(weather_data, consecutive_hot_days=hot_days)
    return result, HEAT_RISK_LABELS.get(result['risk_level'], '低风险')


def load_heat_risk(location, *, tolerate_cache_failure=False):
    """缺测或计算失败时保留天气、留空风险。卡片可在读取缓存失败时返回空结果。"""
    try:
        weather, _ = get_weather_with_cache(location)
    except Exception as exc:
        if not tolerate_cache_failure:
            raise
        logger.warning("加载天气缓存失败，异常类型=%s", type(exc).__name__)
        return None, None, None
    if heat_weather_available(weather):
        try:
            result, label = assess_heat_weather(location, weather)
            return weather, result, label
        except Exception as exc:
            logger.warning("真实天气热风险计算失败，异常类型=%s", type(exc).__name__)
    return weather, None, None
