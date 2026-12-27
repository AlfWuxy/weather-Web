"""解读个人疾病分类模型已经排好序的预测结果。"""
from typing import TypedDict


class PersonalRisk(TypedDict):
    risk_score: float
    risk_level: str
    risk_color: str
    risk_factors: list[str]
    weather_impact: dict[str, object]
    recommendations: list[dict[str, str]]


def interpret_personal_risk(age: float, predictions: list[dict], weather_info: dict | None) -> PersonalRisk:
    """从全部已排序分类计算个人分数，疾病建议只采用前三项。"""
    score = _calculate_risk_score(age, predictions, weather_info)
    if score >= 70:
        level, color = '高风险', 'danger'
    elif score >= 40:
        level, color = '中风险', 'warning'
    else:
        level, color = '低风险', 'success'

    factors = _analyze_risk_factors(age, weather_info, predictions)
    recommendations = _generate_recommendations(age, predictions[:3], weather_info)
    impact = _analyze_weather_impact(weather_info)
    return {
        'risk_score': score,
        'risk_level': level,
        'risk_color': color,
        'risk_factors': factors,
        'weather_impact': impact,
        'recommendations': recommendations,
    }


def _calculate_risk_score(age: float, predictions: list[dict], weather_info: dict | None) -> float:
    """计算综合风险分数"""
    risk_score = 0

    # 基于年龄的风险
    if age >= 70:
        risk_score += 25
    elif age >= 60:
        risk_score += 18
    elif age >= 50:
        risk_score += 10
    elif age < 18:
        risk_score += 8

    # 基于疾病概率的风险
    if predictions:
        top_prob = predictions[0]['probability']
        risk_score += top_prob * 35

        # 如果多个疾病概率都较高
        high_prob_count = sum(1 for p in predictions[:5] if p['probability'] > 0.15)
        if high_prob_count >= 3:
            risk_score += 10

    # 基于天气的风险
    if weather_info:
        temp = weather_info.get('tmean') or weather_info.get('temperature') or 20
        humidity = weather_info.get('humidity') or 70
        aqi = weather_info.get('aqi') or 50
        wind_speed = weather_info.get('wind_speed') or 2.5

        # 确保数值类型
        try:
            temp = float(temp)
            humidity = float(humidity)
            aqi = float(aqi)
            wind_speed = float(wind_speed)
        except (TypeError, ValueError):
            temp, humidity, aqi, wind_speed = 20, 70, 50, 2.5

        # 极端温度
        if temp < 0 or temp > 38:
            risk_score += 15
        elif temp < 5 or temp > 35:
            risk_score += 10
        elif temp < 10 or temp > 32:
            risk_score += 5

        # 极端湿度
        if humidity > 90 or humidity < 30:
            risk_score += 8
        elif humidity > 85 or humidity < 40:
            risk_score += 4

        # 空气质量
        if aqi > 150:
            risk_score += 15
        elif aqi > 100:
            risk_score += 8
        elif aqi > 75:
            risk_score += 4

        # 强风
        if wind_speed > 10:
            risk_score += 5

    return min(risk_score, 100)


def _analyze_risk_factors(age: float, weather_info: dict | None, predictions: list[dict]) -> list[str]:
    """分析风险因素"""
    factors = []

    # 年龄因素
    if age >= 65:
        factors.append(f'年龄({age}岁)属于高风险人群，免疫力相对较低')
    elif age < 10:
        factors.append(f'年龄({age}岁)为儿童，免疫系统发育中')

    if weather_info:
        temp = weather_info.get('tmean') or weather_info.get('temperature') or 20
        humidity = weather_info.get('humidity') or 70
        aqi = weather_info.get('aqi') or 50
        wind_speed = weather_info.get('wind_speed') or 2.5
        feels_like = weather_info.get('feels_like')
        if feels_like is None:
            feels_like = temp  # 默认使用实际温度

        # 确保数值类型
        try:
            temp = float(temp)
            humidity = float(humidity)
            aqi = float(aqi)
            wind_speed = float(wind_speed)
            feels_like = float(feels_like)
        except (TypeError, ValueError):
            temp, humidity, aqi, wind_speed, feels_like = 20, 70, 50, 2.5, 20

        # 温度因素
        if temp < 5:
            factors.append(f'低温天气({temp}°C)增加呼吸道和心血管疾病风险')
        elif temp > 35:
            factors.append(f'高温天气({temp}°C)增加中暑和胃肠道疾病风险')
        elif temp < 10:
            factors.append(f'气温偏低({temp}°C)，注意保暖防寒')
        elif temp > 32:
            factors.append(f'气温偏高({temp}°C)，注意防暑降温')

        # 体感温度
        if feels_like is not None:
            if feels_like < temp - 5:
                factors.append(f'体感温度({feels_like:.1f}°C)明显低于实际温度，风寒效应显著')
            elif feels_like > temp + 5:
                factors.append(f'体感温度({feels_like:.1f}°C)明显高于实际温度，闷热感强')

        # 湿度因素
        if humidity > 85:
            factors.append(f'湿度过高({humidity:.0f}%)，易引发关节炎和皮肤问题')
        elif humidity < 40:
            factors.append(f'湿度过低({humidity:.0f}%)，呼吸道黏膜易干燥')

        # 空气质量
        if aqi > 150:
            factors.append(f'空气质量差(AQI:{aqi})，呼吸系统疾病风险显著增加')
        elif aqi > 100:
            factors.append(f'空气质量一般(AQI:{aqi})，敏感人群需注意')

        # 风速
        if wind_speed > 8:
            factors.append(f'大风天气({wind_speed:.1f}m/s)，体感温度降低，注意防风')

    # 疾病概率因素
    if predictions and predictions[0]['probability'] > 0.5:
        factors.append(f'当前条件下{predictions[0]["disease"]}风险较高({predictions[0]["percentage"]})')

    return factors


def _analyze_weather_impact(weather_info: dict | None) -> dict[str, object]:
    """分析天气对健康的影响"""
    if not weather_info:
        return {'level': '未知', 'description': '无天气数据'}

    impact_score = 0
    impacts = []

    temp = weather_info.get('tmean') or weather_info.get('temperature') or 20
    humidity = weather_info.get('humidity') or 70
    aqi = weather_info.get('aqi') or 50

    # 确保数值类型
    try:
        temp = float(temp)
        humidity = float(humidity)
        aqi = float(aqi)
    except (TypeError, ValueError):
        temp, humidity, aqi = 20, 70, 50

    # 温度影响
    if temp < 5 or temp > 35:
        impact_score += 3
        impacts.append('极端温度')
    elif temp < 10 or temp > 32:
        impact_score += 2
        impacts.append('温度偏离舒适区')
    elif 15 <= temp <= 25:
        impacts.append('温度适宜')

    # 湿度影响
    if humidity > 85 or humidity < 35:
        impact_score += 2
        impacts.append('湿度不适')
    elif 50 <= humidity <= 70:
        impacts.append('湿度适宜')

    # 空气质量影响
    if aqi > 150:
        impact_score += 3
        impacts.append('空气污染严重')
    elif aqi > 100:
        impact_score += 2
        impacts.append('空气轻度污染')
    elif aqi <= 50:
        impacts.append('空气质量优')

    # 综合影响等级
    if impact_score >= 5:
        level = '严重影响'
        color = 'danger'
    elif impact_score >= 3:
        level = '中等影响'
        color = 'warning'
    elif impact_score >= 1:
        level = '轻微影响'
        color = 'info'
    else:
        level = '影响较小'
        color = 'success'

    return {
        'level': level,
        'color': color,
        'score': impact_score,
        'factors': impacts,
        'description': '、'.join(impacts) if impacts else '天气条件良好'
    }


def _generate_recommendations(age: float, top_predictions: list[dict], weather_info: dict | None) -> list[dict[str, str]]:
    """生成健康建议"""
    recommendations = []

    # 基于年龄的建议
    if age >= 65:
        recommendations.append({
            'category': '老年健康',
            'advice': '建议定期测量血压和血糖，外出注意防滑防摔，随身携带常用药物',
            'priority': 'high'
        })
    elif age < 10:
        recommendations.append({
            'category': '儿童健康',
            'advice': '注意营养均衡，保证充足睡眠，避免接触传染源',
            'priority': 'medium'
        })

    if weather_info:
        temp = weather_info.get('tmean', weather_info.get('temperature', 20))
        humidity = weather_info.get('humidity', 70)
        aqi = weather_info.get('aqi', 50)
        wind_speed = weather_info.get('wind_speed', 2.5)

        # 温度相关建议
        if temp < 5:
            recommendations.append({
                'category': '低温防护',
                'advice': '天气寒冷，注意添衣保暖，特别是头部、颈部和脚部。室内保持适宜温度(18-22°C)',
                'priority': 'high'
            })
        elif temp < 10:
            recommendations.append({
                'category': '防寒提醒',
                'advice': '气温较低，早晚温差大，注意保暖防寒，预防感冒',
                'priority': 'medium'
            })
        elif temp > 35:
            recommendations.append({
                'category': '高温防护',
                'advice': '天气炎热，多饮水，避免10-14点高温时段外出，注意防暑降温',
                'priority': 'high'
            })
        elif temp > 30:
            recommendations.append({
                'category': '防暑提醒',
                'advice': '气温较高，适当增加饮水量，饮食清淡，注意食品卫生',
                'priority': 'medium'
            })

        # 湿度相关建议
        if humidity > 85:
            recommendations.append({
                'category': '高湿度提醒',
                'advice': '空气湿度较大，注意室内通风除湿，衣物及时晾晒',
                'priority': 'low'
            })
        elif humidity < 40:
            recommendations.append({
                'category': '干燥提醒',
                'advice': '空气干燥，多饮水，可使用加湿器，注意皮肤保湿',
                'priority': 'low'
            })

        # 空气质量建议
        if aqi > 150:
            recommendations.append({
                'category': '空气质量警告',
                'advice': '空气质量差，建议减少户外活动，外出务必佩戴口罩，使用空气净化器',
                'priority': 'high'
            })
        elif aqi > 100:
            recommendations.append({
                'category': '空气质量提醒',
                'advice': '空气质量一般，敏感人群减少户外活动，外出建议佩戴口罩',
                'priority': 'medium'
            })

        # 大风建议
        if wind_speed > 8:
            recommendations.append({
                'category': '大风提醒',
                'advice': '风力较大，外出注意防风，避免在高大建筑物附近停留',
                'priority': 'medium'
            })

    # 基于预测疾病的建议
    for pred in top_predictions:
        disease = pred['disease']
        if '呼吸' in disease or '支气管' in disease or '肺' in disease:
            recommendations.append({
                'category': '呼吸系统',
                'advice': f'当前{disease}风险较高，注意保暖防寒，保持室内通风，避免接触烟尘',
                'priority': 'high' if pred['probability'] > 0.3 else 'medium'
            })
        elif '胃' in disease or '肠' in disease or '消化' in disease:
            recommendations.append({
                'category': '消化系统',
                'advice': f'当前{disease}风险较高，饮食规律清淡，避免生冷辛辣，注意食品卫生',
                'priority': 'high' if pred['probability'] > 0.3 else 'medium'
            })
        elif '高血压' in disease or '心血管' in disease:
            recommendations.append({
                'category': '心血管系统',
                'advice': f'当前{disease}风险较高，避免剧烈运动，保持情绪稳定，按时服药',
                'priority': 'high' if pred['probability'] > 0.3 else 'medium'
            })

    # 通用建议
    recommendations.append({
        'category': '日常健康',
        'advice': '保持规律作息，适量运动，均衡饮食，如有不适及时就医',
        'priority': 'low'
    })

    # 按优先级排序
    priority_order = {'high': 0, 'medium': 1, 'low': 2}
    recommendations.sort(key=lambda x: priority_order.get(x.get('priority', 'low'), 2))

    return recommendations
