"""七日健康预测的周汇总、风险矩阵和行动建议。"""
import numpy as np


def finite_float(value, default=None):
    """按预报服务的约定转换有限数值。"""
    try:
        parsed = float(value)
    except Exception:
        return default
    return parsed if np.isfinite(parsed) else default


def build_forecast_summary(forecasts, *, model_sources, generated_at, visit_mean):
    """汇总按日期排列的七个日条目，历史均值仅在风险矩阵缺少日基线时使用。"""
    total_expected_visits = 0.0
    total_optimistic_visits = 0.0
    total_worst_case_visits = 0.0
    for row in forecasts:
        visits = row['visits']
        # 周基线沿用点预测口径；逐日情景的 baseline 展示 P50。
        total_expected_visits += finite_float(visits.get('point_estimate'), 0.0) or 0.0
        total_optimistic_visits += finite_float(visits.get('p10'), 0.0) or 0.0
        total_worst_case_visits += finite_float(visits.get('p90'), 0.0) or 0.0

    # 高风险日数比较 P90 原概率，P90 概率产品和行动卡比较展示的一位小数百分比。
    high_risk_days = sum(1 for row in forecasts if row['visits']['probability_exceed_p90'] > 0.3)
    percentages = [finite_float(row.get('probability_high_visits'), 0.0) or 0.0 for row in forecasts]
    predictability_scores = [row['predictability']['score'] for row in forecasts]
    exposures = [row['composite_exposure'] for row in forecasts]
    composite_scores = [finite_float(exposure.get('score'), 0.0) or 0.0 for exposure in exposures]
    summary = {
        'forecast_period': {
            'start': forecasts[0]['date'],
            'end': forecasts[-1]['date'],
        },
        'total_expected_visits': round(total_expected_visits, 0),
        'high_risk_days': high_risk_days,
        'average_daily_visits': round(total_expected_visits / 7, 1),
        'overall_risk': 'high' if high_risk_days >= 3 else 'medium' if high_risk_days >= 1 else 'low',
        'recommendations': _recommendations(forecasts, high_risk_days),
        'scenario_totals': {
            'optimistic_total': round(total_optimistic_visits, 1),
            'baseline_total': round(total_expected_visits, 1),
            'worst_case_total': round(total_worst_case_visits, 1),
            'worst_case_extra': round(max(0.0, total_worst_case_visits - total_expected_visits), 1),
        },
        'probability_products': {
            'days_prob_exceed_p90_ge50': sum(1 for p in percentages if p >= 50.0),
            'days_prob_exceed_p90_ge30': sum(1 for p in percentages if p >= 30.0),
            'days_prob_exceed_p75_ge50': sum(
                1 for row in forecasts
                if (finite_float(row['visits'].get('probability_exceed_p75'), 0.0) or 0.0) * 100.0 >= 50.0
            ),
        },
        'predictability': {
            'average_score': round(sum(predictability_scores) / len(predictability_scores), 1),
            'low_predictability_days': sum(1 for score in predictability_scores if score < 50),
        },
        'composite_exposure': {
            'average_score': round(float(np.mean(composite_scores)), 1),
            'high_risk_days': sum(1 for exposure in exposures if exposure.get('level') == '高'),
        },
        'impact_likelihood_matrix': _impact_likelihood_matrix(forecasts, visit_mean),
        'model_sources': sorted(model_sources),
        'generated_at': generated_at.strftime('%Y-%m-%d %H:%M:%S'),
    }
    summary['role_action_cards'] = _role_action_cards(forecasts, summary)
    return summary


def _impact_likelihood_matrix(forecasts, visit_mean):
    """
    影响×可能性矩阵（类似英气象部门 impact-likelihood 风格）。
    返回 3x3 计数，供前端可视化。
    """
    matrix = {
        'high': {'high': 0, 'medium': 0, 'low': 0},
        'medium': {'high': 0, 'medium': 0, 'low': 0},
        'low': {'high': 0, 'medium': 0, 'low': 0}
    }
    for item in forecasts:
        visits = item['visits']
        point_estimate = finite_float(visits.get('point_estimate'), 0.0) or 0.0
        baseline = finite_float(visits.get('baseline'), visit_mean or 1.0) or 1.0
        ratio = point_estimate / baseline if baseline > 0 else 1.0

        if ratio >= 1.4:
            impact = 'high'
        elif ratio >= 1.1:
            impact = 'medium'
        else:
            impact = 'low'

        prob = finite_float(item.get('probability_high_visits'), 0.0) or 0.0
        if prob >= 50:
            likelihood = 'high'
        elif prob >= 20:
            likelihood = 'medium'
        else:
            likelihood = 'low'

        matrix[impact][likelihood] += 1

    return {
        'impact_levels': ['low', 'medium', 'high'],
        'likelihood_levels': ['low', 'medium', 'high'],
        'cells': matrix
    }


def _recommendations(forecasts, high_risk_days):
    """生成预测建议"""
    recommendations = []

    # 分析高风险天数
    if high_risk_days >= 3:
        recommendations.append({
            'priority': 'high',
            'category': '资源调配',
            'advice': f'未来一周有{high_risk_days}天门诊量预计较高，建议提前增派医护人员'
        })

    # 分析极端天气
    for day in forecasts:
        for event in day['extreme_events'] or []:
            recommendations.append({
                'priority': 'high' if event['severity'] == 'extreme' else 'medium',
                'category': '极端天气',
                'advice': f"{day['date']}: {event['description']}"
            })

    # 温度趋势分析
    temps = [f['temperature']['corrected'] for f in forecasts]
    coolest, warmest = min(temps), max(temps)
    if warmest - coolest > 10:
        recommendations.append({
            'priority': 'medium',
            'category': '温差预警',
            'advice': f'未来一周温差较大({coolest:.0f}°C ~ {warmest:.0f}°C)，注意防范温度骤变影响'
        })

    # 周末高峰预警
    weekend_high = any(
        day['day_of_week'] in ('周六', '周日') and day['risk_level'] in ('红色预警', '橙色预警')
        for day in forecasts
    )
    if weekend_high:
        recommendations.append({
            'priority': 'medium',
            'category': '周末安排',
            'advice': '周末预计有就诊高峰，建议安排值班人员'
        })

    if not recommendations:
        recommendations.append({
            'priority': 'low',
            'category': '常规管理',
            'advice': '未来一周天气和就诊量预计正常，保持常规医疗资源配置'
        })

    return recommendations


def _role_action_cards(forecasts, summary):
    """按角色输出行动卡：居民 / 村医 / 社区干部。"""
    high_days = summary['probability_products']['days_prob_exceed_p90_ge50']
    composite_high_days = summary['composite_exposure']['high_risk_days']
    scenario = summary['scenario_totals']
    baseline_total = finite_float(scenario.get('baseline_total'), 0.0) or 0.0
    worst_total = finite_float(scenario.get('worst_case_total'), baseline_total) or baseline_total
    extra = max(0.0, worst_total - baseline_total)

    resident_cards = [
        {
            'priority': 'high' if high_days else 'medium',
            'title': '居民日常行动',
            'action': '根据预警概率调整外出时段，优先早晚活动，午后减少户外暴露。'
        }
    ]
    if composite_high_days:
        resident_cards.append({
            'priority': 'high',
            'title': '复合暴露防护',
            'action': '出现“高温+污染/湿度”叠加风险，建议补水、降温并减少高强度活动。'
        })

    doctor_cards = [
        {
            'priority': 'high' if high_days else 'medium',
            'title': '村医排班准备',
            'action': f'未来7天最坏情景较基线多约 {round(extra, 1)} 人次，建议提前安排门急诊与随访。'
        }
    ]
    if any((row.get('cap_semantics') or {}).get('urgency') == 'immediate' for row in forecasts):
        doctor_cards.append({
            'priority': 'high',
            'title': '高危人群追踪',
            'action': '对老年慢病与近期不适人群进行电话回访，必要时上门复核。'
        })

    community_cards = [
        {
            'priority': 'high' if high_days >= 2 else 'medium',
            'title': '社区资源调度',
            'action': '根据高风险日分布，动态调整避暑地点开放时段和宣传频次。'
        },
        {
            'priority': 'medium',
            'title': '公众信息发布',
            'action': '同步发布“开始降雨时间/结束时间”和分时段行动建议，减少信息摩擦。'
        }
    ]

    return {
        'resident': resident_cards,
        'doctor': doctor_cards,
        'community': community_cards
    }
