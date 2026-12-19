"""极端天气、气象预警等级与对应行动文案。输入为已有观测，无需供应商配置。"""


import math


def parse_weather_number(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except Exception:
        return default
    return parsed if math.isfinite(parsed) else default


def _wind_speed_ms(weather_data):
    if not isinstance(weather_data, dict):
        return None
    explicit_ms = parse_weather_number(weather_data.get('wind_speed_ms'))
    if explicit_ms is not None:
        return max(0.0, explicit_ms)
    raw = parse_weather_number(weather_data.get('wind_speed'))
    if raw is None:
        return None
    unit = str(weather_data.get('wind_speed_unit') or '').strip().lower()
    source = str(weather_data.get('data_source') or '').strip()
    if unit == 'km/h' or (source in {'QWeather', 'Open-Meteo'} and unit != 'm/s'):
        raw = round(raw / 3.6, 1)
    return max(0.0, raw)


def identify_extreme_weather(weather_data):
    """
    识别极端天气
    定义：
    - 高温：温度>35°C
    - 低温：温度<0°C（都昌亚热带冰点阈值；≤-4°C 为高风险）
    - 温差大：日温差>15°C
    - 高湿度：湿度>85%
    - 强风：风速>10m/s（QWeather/Open-Meteo km/h 自动换算）
    - 空气污染：非估算 AQI>100/150/200
    """
    weather_data = weather_data if isinstance(weather_data, dict) else {}
    extreme_conditions = []
    temp_now = parse_weather_number(weather_data.get('temperature'))
    humidity = parse_weather_number(weather_data.get('humidity'))
    wind_speed = _wind_speed_ms(weather_data)

    # 高温
    if temp_now is not None and temp_now > 35:
        extreme_conditions.append({
            'type': '高温',
            'severity': '高',
            'description': f"当前温度{temp_now}°C，极易引发中暑、心脑血管疾病"
        })

    # 低温（亚热带县域冰点阈值）
    if temp_now is not None and temp_now < 0:
        extreme_conditions.append({
            'type': '低温',
            'severity': '高' if temp_now <= -4 else '中',
            'description': f"当前温度{temp_now}°C，需警惕心脑血管与呼吸道疾病、冻伤及滑倒"
        })

    # 温差大（处理 None 值，避免 TypeError）
    temp_max = parse_weather_number(weather_data.get('temperature_max'))
    temp_min = parse_weather_number(weather_data.get('temperature_min'))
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
    if humidity is not None and humidity > 85:
        extreme_conditions.append({
            'type': '高湿度',
            'severity': '中',
            'description': f"湿度{humidity}%，不利于呼吸道疾病患者"
        })

    # 强风
    if wind_speed is not None and wind_speed > 10:
        extreme_conditions.append({
            'type': '强风',
            'severity': '中',
            'description': f"风速{wind_speed}m/s，老年人应减少外出"
        })

    # 空气污染（忽略估算占位 AQI）
    aqi = None if weather_data.get('aqi_estimated') else parse_weather_number(weather_data.get('aqi'))
    if aqi is not None:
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
    生成天气预警（支持单灾种 CMA 阈值分级与多灾种复合升级）
    """
    weather_data = weather_data if isinstance(weather_data, dict) else {}
    extreme_result = identify_extreme_weather(weather_data)

    if not extreme_result['is_extreme']:
        return None

    conditions = extreme_result['conditions']
    temp_now = parse_weather_number(weather_data.get('temperature'))
    wind_speed = _wind_speed_ms(weather_data)
    aqi = None if weather_data.get('aqi_estimated') else parse_weather_number(weather_data.get('aqi'))

    rank = 1
    if temp_now is not None:
        if temp_now >= 40:
            rank = max(rank, 4)
        elif temp_now >= 37:
            rank = max(rank, 3)
        elif temp_now > 35:
            rank = max(rank, 2)
        if temp_now <= -4:
            rank = max(rank, 3)
        elif temp_now < 0:
            rank = max(rank, 2)
    if aqi is not None:
        if aqi > 300:
            rank = max(rank, 4)
        elif aqi > 200:
            rank = max(rank, 3)
        elif aqi > 150:
            rank = max(rank, 2)
        elif aqi > 100:
            rank = max(rank, 1)
    if wind_speed is not None:
        if wind_speed >= 17.2:
            rank = max(rank, 3)
        elif wind_speed > 10:
            rank = max(rank, 2)
    if any(c['severity'] in ('高', '中') for c in conditions):
        rank = max(rank, 2)

    # 多灾种复合升级
    high_count = sum(1 for c in conditions if c['severity'] == '高')
    med_or_high = sum(1 for c in conditions if c['severity'] in ('高', '中'))
    if high_count >= 2:
        rank = 4
    elif high_count == 1 and med_or_high >= 2:
        rank = max(rank, 3)
    elif high_count == 0 and med_or_high >= 2:
        rank = max(rank, 3)
    elif rank == 1 and len(conditions) >= 2:
        rank = 2

    alert_level = {4: '红色预警', 3: '橙色预警', 2: '黄色预警', 1: '蓝色预警'}[rank]

    # 生成预警内容
    descriptions = [c['description'] for c in conditions]

    alert = {
        'location': location,
        'alert_level': alert_level,
        'alert_type': '、'.join([c['type'] for c in conditions]),
        'description': '；'.join(descriptions),
        'recommendations': _generate_recommendations(conditions)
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

    if '强风' in condition_types:
        recommendations.append('大风天气尽量减少外出，远离临时搭建物与高空坠物风险')

    if '重度空气污染' in condition_types or '中度空气污染' in condition_types:
        recommendations.append('减少户外活动，外出佩戴口罩')
        recommendations.append('呼吸道疾病患者应关闭门窗，使用空气净化器')
    elif '轻度空气污染' in condition_types:
        recommendations.append('敏感及慢病老年人群减少长时间户外活动')

    if '高湿度' in condition_types:
        recommendations.append('注意室内通风除湿')
        recommendations.append('呼吸道疾病患者应谨慎外出')

    return recommendations
