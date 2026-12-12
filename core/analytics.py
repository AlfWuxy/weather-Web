# -*- coding: utf-8 -*-
"""Analytics helpers."""
import math
from datetime import timedelta

from core.db_models import HealthRiskAssessment
from core.time_utils import date_to_utc_start, utc_to_local_date, utcnow


def pearson_corr(x_values, y_values):
    """计算皮尔逊相关系数"""
    if not x_values or not y_values or len(x_values) != len(y_values) or len(x_values) < 2:
        return None
    x_mean = sum(x_values) / len(x_values)
    y_mean = sum(y_values) / len(y_values)
    num = sum((x - x_mean) * (y - y_mean) for x, y in zip(x_values, y_values))
    den_x = math.sqrt(sum((x - x_mean) ** 2 for x in x_values))
    den_y = math.sqrt(sum((y - y_mean) ** 2 for y in y_values))
    if den_x == 0 or den_y == 0:
        return None
    return num / (den_x * den_y)


def get_high_risk_streak(user_id, max_days=14):
    """从当地今天起，逐日按最后一条有效时刻的评估计算，缺一天即停。"""
    if not user_id or type(max_days) is not int or max_days < 1:
        return 0
    end = utcnow()
    today = utc_to_local_date(end)
    start = date_to_utc_start(today - timedelta(days=max_days - 1))
    model = HealthRiskAssessment
    rows = model.query.with_entities(model.assessment_date, model.risk_level).filter(
        model.user_id == user_id, model.assessment_date >= start, model.assessment_date <= end
    ).order_by(model.assessment_date.desc(), model.id.desc())
    streak = 0
    expected = today
    for date, level in rows:
        day = utc_to_local_date(date)
        if day > expected:
            continue
        if day != expected or level != '高风险':
            break
        streak += 1
        if streak >= max_days:
            break
        expected -= timedelta(days=1)
    return streak
