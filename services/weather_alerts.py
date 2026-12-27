"""极端天气、气象预警等级与对应行动文案。输入为已有观测，无需供应商配置。"""

from typing import Literal

from utils.parsers import parse_finite_number

CARE_HEAT_C = 35
CARE_COLD_C = 5


def care_temperature_trigger(
    maximum: float | str | None, minimum: float | str | None,
) -> Literal['heat', 'cold'] | None:
    """日极值触发的照护提醒。调用方先核验来源和各自的必填项，两端同时触发时高温优先。"""
    high = parse_finite_number(maximum)
    if high is not None and high >= CARE_HEAT_C:
        return 'heat'
    low = parse_finite_number(minimum)
    if low is not None and low <= CARE_COLD_C:
        return 'cold'
    return None


def identify_extreme_weather(weather_data):
    """
    识别极端天气
    定义：
    - 高温：温度>35°C
    - 低温：温度<-10°C
    - 温差大：日温差>15°C
    - 高湿度：湿度>85%
    - 强风：风速>10m/s
    - 重度污染：AQI>200
    """
    extreme_conditions = []
    temp_now = parse_finite_number(weather_data.get('temperature'), 0.0)
    humidity = parse_finite_number(weather_data.get('humidity'), 0.0)
    wind_speed = parse_finite_number(weather_data.get('wind_speed'), 0.0)

    # 高温
    if temp_now > 35:
        extreme_conditions.append({
            'type': '高温',
            'severity': '高',
            'description': f"当前温度{temp_now}°C，极易引发中暑、心脑血管疾病"
        })

    # 低温
    if temp_now < -10:
        extreme_conditions.append({
            'type': '低温',
            'severity': '高',
            'description': f"当前温度{temp_now}°C，需警惕呼吸道疾病、冻伤"
        })

    # 温差大（处理 None 值，避免 TypeError）
    temp_max = parse_finite_number(weather_data.get('temperature_max'))
    temp_min = parse_finite_number(weather_data.get('temperature_min'))
    temp_range_source = str(weather_data.get('temperature_range_source') or '').strip().lower()
    temp_range_confidence = str(weather_data.get('temperature_range_confidence') or '').strip().lower()
    if temp_max is not None and temp_min is not None:
        temp_diff = temp_max - temp_min
    else:
        temp_diff = None

    # 明确标记 unavailable/heuristic 的来源不参与高风险温差规则
    range_usable = True
    if temp_range_source in {'unavailable', 'heuristic'}:
        range_usable = False
    # 小时样本过少时，保守地不触发“温差过大”强规则
    if temp_range_source == 'hourly' and temp_range_confidence == 'none':
        range_usable = False

    if temp_diff is not None and temp_diff > 15 and range_usable:
        extreme_conditions.append({
            'type': '温差过大',
            'severity': '中',
            'description': f"日温差达{temp_diff}°C，易引发感冒、关节炎复发"
        })

    # 高湿度
    if humidity > 85:
        extreme_conditions.append({
            'type': '高湿度',
            'severity': '中',
            'description': f"湿度{humidity}%，不利于呼吸道疾病患者"
        })

    # 强风
    if wind_speed > 10:
        extreme_conditions.append({
            'type': '强风',
            'severity': '中',
            'description': f"风速{wind_speed}m/s，老年人应减少外出"
        })

    # 空气污染
    aqi = parse_finite_number(weather_data.get('aqi'), 0.0)
    if aqi > 200:
        extreme_conditions.append({
            'type': '重度空气污染',
            'severity': '高',
            'description': f"AQI达{aqi}，严重影响呼吸系统，建议佩戴口罩"
        })
    elif aqi > 150:
        extreme_conditions.append({
            'type': '中度空气污染',
            'severity': '中',
            'description': f"AQI达{aqi}，敏感人群应减少户外活动"
        })
    elif aqi > 100:
        extreme_conditions.append({
            'type': '轻度空气污染',
            'severity': '低',
            'description': f"AQI达{aqi}，建议减少长时间户外活动"
        })

    return {
        'is_extreme': len(extreme_conditions) > 0,
        'conditions': extreme_conditions
    }


def generate_weather_alert(location, weather_data):
    """
    生成天气预警
    """
    extreme_result = identify_extreme_weather(weather_data)

    if not extreme_result['is_extreme']:
        return None

    # 确定预警等级（蓝/黄/橙/红）
    severity_weights = {'高': 3, '中': 2, '低': 1}
    severity_score = sum(severity_weights.get(c['severity'], 1) for c in extreme_result['conditions'])
    if severity_score >= 6:
        alert_level = '红色预警'
    elif severity_score >= 4:
        alert_level = '橙色预警'
    elif severity_score >= 2:
        alert_level = '黄色预警'
    else:
        alert_level = '蓝色预警'

    # 生成预警内容
    descriptions = [c['description'] for c in extreme_result['conditions']]

    alert = {
        'location': location,
        'alert_level': alert_level,
        'alert_type': '、'.join([c['type'] for c in extreme_result['conditions']]),
        'description': '；'.join(descriptions),
        'recommendations': _generate_recommendations(extreme_result['conditions'])
    }

    return alert


def _generate_recommendations(conditions):
    """根据极端天气条件生成健康建议"""
    recommendations = []

    condition_types = [c['type'] for c in conditions]

    if '高温' in condition_types:
        recommendations.append('避免在高温时段外出，及时补充水分')
        recommendations.append('老年人和慢性病患者应待在阴凉处')

    if '低温' in condition_types:
        recommendations.append('注意保暖，特别是头部和四肢')
        recommendations.append('心血管疾病患者应避免剧烈运动')

    if '温差过大' in condition_types:
        recommendations.append('早晚注意增减衣物')
        recommendations.append('关节炎患者应注意关节保暖')

    if '重度空气污染' in condition_types or '中度空气污染' in condition_types:
        recommendations.append('减少户外活动，外出佩戴口罩')
        recommendations.append('呼吸道疾病患者应关闭门窗，使用空气净化器')

    if '高湿度' in condition_types:
        recommendations.append('注意室内通风除湿')
        recommendations.append('呼吸道疾病患者应谨慎外出')

    return recommendations
