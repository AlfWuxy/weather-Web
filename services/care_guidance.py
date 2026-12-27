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
    if risk_label not in HEAT_RISK_LABELS.values():
        return []
    if risk_label == '极高':
        return [
            {'id': 'stay_cool', 'title': '优先留在凉爽的室内', 'detail': '核对室温和降温设备，暂缓非必要的户外活动。'},
            {'id': 'contact_now', 'title': '联系家人或邻里', 'detail': '确认对方能否帮忙，约好下一次联系时间。'},
            {'id': 'cooling_center', 'title': '提前确认能去哪里避暑', 'detail': '先核实场所是否开放，再安排往返和陪同。'},
        ]
    if risk_label == '高风险':
        return [
            {'id': 'stay_indoor', 'title': '避开最热的时段', 'detail': '出门前核对往返的气温和沿途可休息的地方。'},
            {'id': 'hydrate', 'title': '提前备好饮用水', 'detail': '如有饮水限制，按医生的安排执行。'},
            {'id': 'check_in', 'title': '约好今天的联系时间', 'detail': '和家人商量，若临时需要帮助可以联系谁。'},
        ]
    if risk_label == '中风险':
        return [
            {'id': 'avoid_sun', 'title': '减少连续暴晒', 'detail': '核对往返时段的气温，安排途中休息。'},
            {'id': 'cooling', 'title': '准备遮阳降温物品', 'detail': '核对室温和降温条件，天气炎热时不要只靠电风扇。'},
            {'id': 'watch_signs', 'title': '留意身体感受', 'detail': '不舒服时及时停下休息，必要时寻求帮助。'},
        ]
    return [
        {'id': 'water', 'title': '按需备水和喝水', 'detail': '按平时安排备水，如有饮水限制请遵医嘱。'},
        {'id': 'ventilate', 'title': '先看天气再通风', 'detail': '结合当地空气质量提示和室内外温度决定是否开窗。'},
        {'id': 'shade', 'title': '出门留意遮阳', 'detail': '出发前再看看天气和预警，按需带上遮阳用品。'},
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
    # 未知等级不能显示成低风险，或用来生成低风险清单。
    level = result.get('risk_level') if isinstance(result, dict) else None
    label = HEAT_RISK_LABELS.get(level) if isinstance(level, str) else None
    return (result, label) if label else (None, None)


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
